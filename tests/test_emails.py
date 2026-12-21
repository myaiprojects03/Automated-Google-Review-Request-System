"""Phase 4: templates, delivery, the send/reminder cycle, retries, unsubscribe."""

import smtplib
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select, text
from sqlalchemy.orm import sessionmaker

from app import clock
from app.config import Settings
from app.db import init_db, make_engine
from app.email_templates import TemplateError, load_templates, render
from app.emails import run_emails
from app.mailer import (
    DeliveryError,
    MailerNotReady,
    OutboxMailer,
    OutgoingEmail,
    SmtpMailer,
    build_mailer,
    build_message,
)
from app.main import create_app
from app.models import (
    ActivityLog,
    Customer,
    EmailLog,
    EmailStatus,
    ReminderStatus,
    ReviewRequest,
    ReviewStatus,
)
from app.unsubscribe import apply_unsubscribe, make_token, read_token, unsubscribe_url

NOW = datetime(2026, 12, 21, 9, 30, tzinfo=timezone.utc)


@pytest.fixture
def factory(engine):
    return sessionmaker(engine, expire_on_commit=False)


class FakeMailer:
    """Records what would be sent. `plan` lists outcomes, one per delivery attempt."""

    mode = "outbox"

    def __init__(self, plan=None):
        self.sent: list[OutgoingEmail] = []
        self.attempts = 0
        self.plan = list(plan or [])

    def deliver(self, email):
        self.attempts += 1
        outcome = self.plan.pop(0) if self.plan else None
        if outcome is not None:
            raise outcome
        self.sent.append(email)


def temporary(message="mail server busy"):
    return DeliveryError(message, permanent=False)


def permanent(message="mailbox does not exist"):
    return DeliveryError(message, permanent=True)


def add_request(factory, qb_id="C1", name="Ali Khan", email="ali@example.com", invoice="I1", paid=None, **fields):
    with factory() as session:
        customer = session.scalar(select(Customer).where(Customer.qb_customer_id == qb_id))
        if customer is None:
            customer = Customer(qb_customer_id=qb_id, name=name, email=email)
            session.add(customer)
            session.flush()
        request = ReviewRequest(
            invoice_id=invoice, customer_id=customer.id, payment_date=paid or clock.now(), **fields
        )
        session.add(request)
        session.commit()
        return request.id


def get(factory, request_id):
    with factory() as session:
        request = session.get(ReviewRequest, request_id)
        session.expunge(request)
        return request


def emails(factory, **where):
    with factory() as session:
        return list(session.scalars(select(EmailLog).filter_by(**where).order_by(EmailLog.id)))


def events(factory, name):
    with factory() as session:
        return list(session.scalars(select(ActivityLog).where(ActivityLog.event == name)))


def run(settings, factory, mailer):
    return run_emails(settings, factory, mailer)


# --- templates --------------------------------------------------------------------


def write_template(tmp_path, initial_body="Hi {customer_name} {review_link} {unsubscribe_link}", subject="Hi"):
    path = tmp_path / "t.toml"
    path.write_text(
        f'[initial]\nsubject = "{subject}"\nbody = """{initial_body}"""\n'
        f'[reminder]\nsubject = "Again"\nbody = """{{review_link}} {{unsubscribe_link}}"""\n',
        encoding="utf-8",
    )
    return path


def test_the_shipped_template_file_is_valid(settings):
    templates = load_templates(settings.email_templates_file)
    assert "{review_link}" in templates.initial.body
    assert "{unsubscribe_link}" in templates.reminder.body


def test_render_fills_in_every_placeholder(settings):
    templates = load_templates(settings.email_templates_file)
    mail = render(
        templates.initial,
        customer_name="Ali Khan",
        company_name="Acme",
        review_link="https://g.page/r/X/review",
        unsubscribe_link="http://x/unsubscribe/1.abc",
    )
    assert "Ali Khan" in mail.text and "Acme" in mail.subject
    assert "https://g.page/r/X/review" in mail.text and "http://x/unsubscribe/1.abc" in mail.text
    assert 'href="https://g.page/r/X/review"' in mail.html
    assert "{" not in mail.text


def test_customer_names_cannot_inject_html_or_headers(settings):
    templates = load_templates(settings.email_templates_file)
    mail = render(
        templates.initial,
        customer_name="<script>alert(1)</script>\r\nBcc: evil@example.com",
        company_name="Acme\nX-Evil: 1",
        review_link="https://g.page/r/X",
        unsubscribe_link="http://x/u",
    )
    assert "<script>" not in mail.html
    assert "\n" not in mail.subject and "\r" not in mail.subject
    assert "Bcc:" not in mail.subject


def test_a_name_with_curly_brackets_does_not_break_rendering(settings):
    templates = load_templates(settings.email_templates_file)
    mail = render(templates.initial, customer_name="{review_link} {0}", company_name="A",
                  review_link="https://x", unsubscribe_link="https://u")
    assert "{review_link} {0}" in mail.text


def test_blank_name_falls_back_to_a_greeting(settings):
    templates = load_templates(settings.email_templates_file)
    mail = render(templates.initial, customer_name="  ", company_name="A",
                  review_link="https://x", unsubscribe_link="https://u")
    assert "Hi there," in mail.text


@pytest.mark.parametrize(
    "body, problem",
    [
        ("Hi {customer_nam} {review_link} {unsubscribe_link}", "unknown placeholder"),
        ("Hi {customer_name.__class__} {review_link} {unsubscribe_link}", "unknown placeholder"),
        ("Hi {customer_name!r} {review_link} {unsubscribe_link}", "unknown placeholder"),
        ("Hi {customer_name} {unsubscribe_link}", "{review_link}"),
        ("Hi {customer_name} {review_link}", "{unsubscribe_link}"),
        ("Hi {customer_name {review_link} {unsubscribe_link}", "curly bracket"),
    ],
)
def test_bad_templates_are_rejected_with_a_clear_message(tmp_path, body, problem):
    with pytest.raises(TemplateError, match=problem if problem.startswith("{") is False else problem.replace("{", r"\{")):
        load_templates(write_template(tmp_path, body))


def test_missing_or_broken_template_file(tmp_path):
    with pytest.raises(TemplateError, match="not found"):
        load_templates(tmp_path / "nope.toml")
    broken = tmp_path / "broken.toml"
    broken.write_text("[initial\nsubject=", encoding="utf-8")
    with pytest.raises(TemplateError, match="could not be read"):
        load_templates(broken)


def test_a_literal_curly_bracket_can_be_written_doubled(tmp_path):
    templates = load_templates(write_template(tmp_path, "{{hello}} {review_link} {unsubscribe_link}"))
    mail = render(templates.initial, customer_name="A", company_name="B",
                  review_link="https://x", unsubscribe_link="https://u")
    assert "{hello}" in mail.text


# --- mailer -----------------------------------------------------------------------


def outgoing():
    return OutgoingEmail(to="ali@example.com", subject="Hello", text="Plain", html="<p>Rich</p>",
                         unsubscribe_url="http://x/unsubscribe/1.abc")


def test_message_has_both_versions_and_an_unsubscribe_header():
    message = build_message(outgoing(), "Acme <reviews@acme.test>")
    assert message["To"] == "ali@example.com" and message["From"] == "Acme <reviews@acme.test>"
    assert message["List-Unsubscribe"] == "<http://x/unsubscribe/1.abc>"
    assert message.get_body(("plain",)).get_content().strip() == "Plain"
    assert "Rich" in message.get_body(("html",)).get_content()
    assert message["Message-ID"].endswith("@acme.test>")


def test_smtp_mailer_refuses_to_start_without_settings(settings):
    with pytest.raises(MailerNotReady):
        SmtpMailer(settings.model_copy(update={"email_mode": "smtp"}))


def test_outbox_mode_is_the_default_mailer(settings):
    assert isinstance(build_mailer(settings), OutboxMailer)


class FakeSmtp:
    """Stands in for smtplib.SMTP and fails in the way the test asks."""

    fail_at = None
    error = None
    log: list = []

    def __init__(self, host, port, timeout=None, context=None):
        self.log = FakeSmtp.log = [("connect", host, port)]
        self._maybe("connect")

    def _maybe(self, step):
        if FakeSmtp.fail_at == step:
            raise FakeSmtp.error

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def ehlo(self):
        self.log.append("ehlo")

    def has_extn(self, name):
        return True

    def starttls(self, context=None):
        self.log.append("starttls")

    def login(self, user, password):
        self._maybe("login")
        self.log.append(("login", user))

    def send_message(self, message):
        self._maybe("send")
        self.log.append(("send", message["To"]))


@pytest.fixture
def smtp_settings(settings):
    return settings.model_copy(
        update={"email_mode": "smtp", "smtp_host": "smtp.test", "smtp_port": 2525, "smtp_user": "u",
                "smtp_password": SecretStr("pw-9f3k-distinctive"), "smtp_from": "Acme <a@acme.test>"}
    )


@pytest.fixture
def fake_smtp(monkeypatch):
    FakeSmtp.fail_at = FakeSmtp.error = None
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSmtp)
    return FakeSmtp


def test_smtp_sends_over_an_encrypted_login(smtp_settings, fake_smtp):
    SmtpMailer(smtp_settings).deliver(outgoing())
    assert "starttls" in fake_smtp.log
    assert ("login", "u") in fake_smtp.log and ("send", "ali@example.com") in fake_smtp.log
    assert fake_smtp.log.index("starttls") < fake_smtp.log.index(("login", "u"))  # never log in unencrypted


@pytest.mark.parametrize(
    "step, error, permanent_flag",
    [
        ("login", smtplib.SMTPAuthenticationError(535, b"bad login"), False),
        ("send", smtplib.SMTPRecipientsRefused({"a@b.c": (550, b"no such user")}), True),
        ("send", smtplib.SMTPSenderRefused(550, b"bad sender", "a@acme.test"), True),
        ("send", smtplib.SMTPResponseException(554, b"rejected"), True),
        ("send", smtplib.SMTPResponseException(451, b"try later"), False),
        ("connect", smtplib.SMTPConnectError(421, b"busy"), False),
        ("connect", ConnectionRefusedError(), False),
        ("connect", TimeoutError(), False),
        ("send", smtplib.SMTPServerDisconnected("gone"), False),
    ],
)
def test_smtp_errors_are_sorted_into_retry_or_give_up(smtp_settings, fake_smtp, step, error, permanent_flag):
    fake_smtp.fail_at, fake_smtp.error = step, error
    with pytest.raises(DeliveryError) as caught:
        SmtpMailer(smtp_settings).deliver(outgoing())
    assert caught.value.permanent is permanent_flag


def test_error_messages_do_not_leak_the_smtp_password(smtp_settings, fake_smtp):
    fake_smtp.fail_at, fake_smtp.error = "login", smtplib.SMTPAuthenticationError(535, b"bad login")
    with pytest.raises(DeliveryError) as caught:
        SmtpMailer(smtp_settings).deliver(outgoing())
    assert "pw-9f3k-distinctive" not in str(caught.value)


# --- unsubscribe tokens -----------------------------------------------------------


def test_unsubscribe_token_round_trip_and_forgery():
    token = make_token("secret", 7)
    assert read_token("secret", token) == 7
    assert read_token("other-secret", token) is None
    assert read_token("secret", "8." + token.split(".")[1]) is None  # another customer's ID
    for bad in ["", "abc", "7.", ".abc", "7.abc", "-1.abc", "7.7.7"]:
        assert read_token("secret", bad) is None
    assert read_token("", token) is None


# --- sending the first email ------------------------------------------------------


def test_an_eligible_request_is_emailed_and_recorded(settings, factory):
    rid = add_request(factory)
    mailer = FakeMailer()
    result = run(settings, factory, mailer)

    assert result.status == "ok" and result.sent == 1
    request = get(factory, rid)
    assert request.email_status is EmailStatus.SENT
    assert request.initial_email_sent_at == clock.now() or request.initial_email_sent_at <= clock.now()
    assert request.reminder_status is ReminderStatus.PENDING
    assert request.reminder_due_at - request.initial_email_sent_at == timedelta(days=7)
    assert request.send_started_at is None and request.email_attempts == 1

    [mail] = mailer.sent
    assert mail.to == "ali@example.com" and "Acme Home Services" in mail.subject
    assert settings.review_link in mail.text and "/unsubscribe/" in mail.text
    [log] = emails(factory)
    assert (log.kind, log.status, log.recipient) == ("initial", "sent", "ali@example.com")


def test_sending_starts_the_waiting_period(settings, factory):
    add_request(factory)
    run(settings, factory, FakeMailer())
    with factory() as session:
        customer = session.scalar(select(Customer))
        sent = session.scalar(select(ReviewRequest)).initial_email_sent_at
    assert customer.next_eligible_at is not None
    assert customer.next_eligible_at.date() >= sent.date() + timedelta(days=28 * 6 - 3)


def test_running_again_never_sends_a_second_email(settings, factory):
    add_request(factory)
    mailer = FakeMailer()
    run(settings, factory, mailer)
    for _ in range(3):
        run(settings, factory, mailer)
    assert len(mailer.sent) == 1 and len(emails(factory)) == 1


def test_ineligible_requests_are_skipped_not_emailed(settings, factory):
    add_request(factory, qb_id="C1", email=None, invoice="I1")
    add_request(factory, qb_id="C2", email="not-an-email", invoice="I2")
    mailer = FakeMailer()
    result = run(settings, factory, mailer)
    assert result.sent == 0 and mailer.attempts == 0


def test_two_invoices_of_one_customer_send_one_email(settings, factory):
    add_request(factory, invoice="I1", paid=NOW)
    add_request(factory, invoice="I2", paid=NOW + timedelta(hours=1))
    mailer = FakeMailer()
    run(settings, factory, mailer)
    assert len(mailer.sent) == 1


def test_the_wording_is_read_fresh_each_run(settings, factory, tmp_path):
    path = write_template(tmp_path, "FIRST {review_link} {unsubscribe_link}")
    settings = settings.model_copy(update={"email_templates_file": path})
    add_request(factory, qb_id="C1", invoice="I1")
    first = FakeMailer()
    run(settings, factory, first)
    write_template(tmp_path, "SECOND {review_link} {unsubscribe_link}")
    add_request(factory, qb_id="C2", email="b@example.com", invoice="I2")
    second = FakeMailer()
    run(settings, factory, second)
    assert "FIRST" in first.sent[0].text and "SECOND" in second.sent[0].text


# --- failures and retries ---------------------------------------------------------


def test_a_temporary_failure_is_retried_on_the_next_run(settings, factory):
    rid = add_request(factory)
    mailer = FakeMailer([temporary()])
    first = run(settings, factory, mailer)
    assert first.will_retry == 1 and first.sent == 0
    request = get(factory, rid)
    assert request.email_status is EmailStatus.PENDING and request.email_attempts == 1
    assert "mail server busy" in request.last_error and request.send_started_at is None

    second = run(settings, factory, mailer)
    assert second.sent == 1 and get(factory, rid).email_status is EmailStatus.SENT
    assert get(factory, rid).last_error is None
    assert [e.status for e in emails(factory)] == ["failed", "sent"]


def test_it_gives_up_after_the_maximum_number_of_attempts(settings, factory):
    settings = settings.model_copy(update={"email_max_attempts": 3})
    rid = add_request(factory)
    mailer = FakeMailer([temporary()] * 10)
    for _ in range(3):
        run(settings, factory, mailer)
    request = get(factory, rid)
    assert request.email_status is EmailStatus.FAILED and request.email_attempts == 3
    run(settings, factory, mailer)  # a failed request is final
    assert mailer.attempts == 3
    assert len(events(factory, "email_failed")) == 1


def test_a_rejected_address_fails_at_once_without_retrying(settings, factory):
    rid = add_request(factory)
    mailer = FakeMailer([permanent()])
    result = run(settings, factory, mailer)
    assert result.failed == 1
    assert get(factory, rid).email_status is EmailStatus.FAILED
    run(settings, factory, mailer)
    assert mailer.attempts == 1


def test_a_down_mail_server_stops_the_run_instead_of_hammering_it(settings, factory):
    for n in range(4):
        add_request(factory, qb_id=f"C{n}", email=f"c{n}@example.com", invoice=f"I{n}")
    mailer = FakeMailer([temporary()] * 10)
    result = run(settings, factory, mailer)
    assert mailer.attempts == 1 and result.will_retry == 1


def test_one_bad_address_does_not_stop_the_others(settings, factory):
    add_request(factory, qb_id="C1", email="a@example.com", invoice="I1", paid=NOW)
    add_request(factory, qb_id="C2", email="b@example.com", invoice="I2", paid=NOW + timedelta(minutes=1))
    mailer = FakeMailer([permanent()])
    result = run(settings, factory, mailer)
    assert result.failed == 1 and result.sent == 1


def test_the_send_marker_is_saved_before_the_mail_server_is_contacted(settings, factory):
    """The whole duplicate protection depends on this order."""
    rid = add_request(factory)
    seen = {}

    class Watching(FakeMailer):
        def deliver(self, email):
            seen["marker"] = get(factory, rid).send_started_at  # read from the database, mid-send
            seen["attempts"] = get(factory, rid).email_attempts
            super().deliver(email)

    run(settings, factory, Watching())
    assert seen["marker"] is not None and seen["attempts"] == 1
    assert get(factory, rid).send_started_at is None  # cleared once the outcome is known


def test_the_marker_is_also_saved_before_a_reminder_goes_out(settings, factory):
    rid = sent_request(factory)
    clock.advance(timedelta(days=8))
    seen = {}

    class Watching(FakeMailer):
        def deliver(self, email):
            seen["marker"] = get(factory, rid).send_started_at
            super().deliver(email)

    run(settings, factory, Watching())
    assert seen["marker"] is not None and get(factory, rid).send_started_at is None


def test_a_crash_mid_send_is_flagged_and_never_resent(settings, factory):
    """send_started_at left behind = outcome unknown = do not risk a duplicate."""
    rid = add_request(factory, send_started_at=clock.now(), email_attempts=1)
    mailer = FakeMailer()
    result = run(settings, factory, mailer)
    assert result.interrupted == 1 and mailer.attempts == 0
    request = get(factory, rid)
    assert request.email_status is EmailStatus.FAILED and request.send_started_at is None
    assert "not known whether" in request.last_error
    assert events(factory, "email_interrupted")


def test_a_crash_mid_reminder_cancels_it_instead_of_resending(settings, factory):
    rid = add_request(
        factory, email_status=EmailStatus.SENT, initial_email_sent_at=NOW,
        reminder_status=ReminderStatus.PENDING, reminder_due_at=NOW, send_started_at=NOW,
    )
    mailer = FakeMailer()
    run(settings, factory, mailer)
    request = get(factory, rid)
    assert request.reminder_status is ReminderStatus.CANCELLED and mailer.attempts == 0
    assert events(factory, "reminder_interrupted")


def test_an_unexpected_error_is_reported_not_raised(settings, factory):
    add_request(factory)

    class Broken(FakeMailer):
        def deliver(self, email):
            raise RuntimeError("boom")

    result = run(settings, factory, Broken())
    assert result.status == "error" and "boom" in result.message
    assert events(factory, "email_error")


def test_the_second_run_while_one_is_active_is_turned_away(settings, factory):
    import app.emails as module

    assert module._email_lock.acquire(blocking=False)
    try:
        assert run(settings, factory, FakeMailer()).status == "busy"
    finally:
        module._email_lock.release()


# --- problems with the setup ------------------------------------------------------


def test_smtp_mode_with_missing_settings_reports_not_ready_once(settings, factory):
    add_request(factory)
    smtp = settings.model_copy(update={"email_mode": "smtp"})
    first = run_emails(smtp, factory)
    assert first.status == "not_ready"
    run_emails(smtp, factory)
    assert len(events(factory, "email_not_ready")) == 1  # logged once, not every run
    assert get(factory, 1).email_status is EmailStatus.PENDING  # nothing lost; it waits


def test_a_broken_template_stops_sending_with_a_clear_error(settings, factory, tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text("[initial]\nsubject='x'\nbody='no links'\n[reminder]\nsubject='y'\nbody='z'\n")
    add_request(factory)
    result = run(settings.model_copy(update={"email_templates_file": bad}), factory, FakeMailer())
    assert result.status == "error" and "must contain" in result.message


def test_problem_recovery_is_logged(settings, factory):
    add_request(factory)
    smtp = settings.model_copy(update={"email_mode": "smtp"})
    run_emails(smtp, factory)
    run(settings, factory, FakeMailer())
    assert events(factory, "email_recovered")


def test_an_empty_secret_key_blocks_sending(settings, factory):
    add_request(factory)
    result = run(settings.model_copy(update={"secret_key": SecretStr("")}), factory, FakeMailer())
    assert result.status == "not_ready"


# --- reminders --------------------------------------------------------------------


def sent_request(factory, **fields):
    return add_request(
        factory,
        email_status=EmailStatus.SENT,
        initial_email_sent_at=clock.now(),
        reminder_status=ReminderStatus.PENDING,
        reminder_due_at=clock.now() + timedelta(days=7),
        **fields,
    )


def test_a_reminder_is_not_sent_early(settings, factory):
    rid = sent_request(factory)
    clock.advance(timedelta(days=6, hours=23))
    mailer = FakeMailer()
    run(settings, factory, mailer)
    assert mailer.attempts == 0 and get(factory, rid).reminder_status is ReminderStatus.PENDING


def test_a_reminder_is_sent_once_seven_days_have_passed(settings, factory):
    rid = sent_request(factory)
    clock.advance(timedelta(days=7, minutes=1))
    mailer = FakeMailer()
    result = run(settings, factory, mailer)
    assert result.reminders_sent == 1
    request = get(factory, rid)
    assert request.reminder_status is ReminderStatus.SENT and request.reminder_sent_at is not None
    assert "reminder" in mailer.sent[0].subject.lower()
    assert [e.kind for e in emails(factory)] == ["reminder"]


def test_exactly_one_reminder_is_ever_sent(settings, factory):
    sent_request(factory)
    clock.advance(timedelta(days=8))
    mailer = FakeMailer()
    for _ in range(4):
        run(settings, factory, mailer)
    clock.advance(timedelta(days=30))
    run(settings, factory, mailer)
    assert len(mailer.sent) == 1


def test_a_received_review_cancels_the_reminder(settings, factory):
    rid = sent_request(factory, review_status=ReviewStatus.RECEIVED, review_received_at=clock.now())
    clock.advance(timedelta(days=8))
    mailer = FakeMailer()
    result = run(settings, factory, mailer)
    request = get(factory, rid)
    assert request.reminder_status is ReminderStatus.CANCELLED and mailer.attempts == 0
    assert result.reminders_cancelled == 1 and request.reminder_note == "Review already received"


def test_a_review_on_another_invoice_of_the_same_person_also_cancels_it(settings, factory):
    rid = sent_request(factory, invoice="I1")
    add_request(factory, invoice="I0", review_status=ReviewStatus.RECEIVED,
                review_received_at=clock.now(), email_status=EmailStatus.SKIPPED)
    clock.advance(timedelta(days=8))
    run(settings, factory, FakeMailer())
    assert get(factory, rid).reminder_status is ReminderStatus.CANCELLED


def test_an_unsubscribed_customer_gets_no_reminder(settings, factory):
    rid = sent_request(factory)
    with factory() as session:
        apply_unsubscribe(session, session.scalar(select(Customer)))
        session.commit()
    assert get(factory, rid).reminder_status is ReminderStatus.CANCELLED  # cancelled at once
    clock.advance(timedelta(days=8))
    mailer = FakeMailer()
    run(settings, factory, mailer)
    assert mailer.attempts == 0


def test_a_very_late_reminder_is_cancelled_not_sent(settings, factory):
    rid = sent_request(factory)
    clock.advance(timedelta(days=7 + 15))  # the app was off for two weeks
    mailer = FakeMailer()
    run(settings, factory, mailer)
    request = get(factory, rid)
    assert request.reminder_status is ReminderStatus.CANCELLED and mailer.attempts == 0
    assert "late" in request.reminder_note


def test_a_slightly_late_reminder_is_still_sent(settings, factory):
    rid = sent_request(factory)
    clock.advance(timedelta(days=7 + 13))
    run(settings, factory, FakeMailer())
    assert get(factory, rid).reminder_status is ReminderStatus.SENT


def test_a_customer_whose_email_became_invalid_gets_no_reminder(settings, factory):
    rid = sent_request(factory)
    with factory() as session:
        session.scalar(select(Customer)).email = None
        session.commit()
    clock.advance(timedelta(days=8))
    run(settings, factory, FakeMailer())
    assert get(factory, rid).reminder_status is ReminderStatus.CANCELLED


def test_reminder_failures_retry_then_end_in_a_final_state(settings, factory):
    settings = settings.model_copy(update={"email_max_attempts": 2})
    rid = sent_request(factory)
    clock.advance(timedelta(days=8))
    mailer = FakeMailer([temporary(), temporary()])
    run(settings, factory, mailer)
    assert get(factory, rid).reminder_status is ReminderStatus.PENDING
    run(settings, factory, mailer)
    request = get(factory, rid)
    assert request.reminder_status is ReminderStatus.CANCELLED  # never left pending forever
    assert "Gave up" in request.reminder_note
    run(settings, factory, mailer)
    assert mailer.attempts == 2


def test_a_reminder_that_fails_once_is_sent_on_the_retry(settings, factory):
    rid = sent_request(factory)
    clock.advance(timedelta(days=8))
    mailer = FakeMailer([temporary()])
    run(settings, factory, mailer)
    run(settings, factory, mailer)
    assert get(factory, rid).reminder_status is ReminderStatus.SENT and len(mailer.sent) == 1


def test_the_reminder_period_follows_the_setting(settings, factory):
    settings = settings.model_copy(update={"reminder_after_days": 3})
    add_request(factory)
    run(settings, factory, FakeMailer())
    with factory() as session:
        request = session.scalar(select(ReviewRequest))
        assert request.reminder_due_at - request.initial_email_sent_at == timedelta(days=3)


# --- unsubscribing ----------------------------------------------------------------


def test_an_unsubscribed_customer_is_never_emailed(settings, factory):
    add_request(factory)
    with factory() as session:
        apply_unsubscribe(session, session.scalar(select(Customer)))
        session.commit()
    mailer = FakeMailer()
    run(settings, factory, mailer)
    with factory() as session:
        request = session.scalar(select(ReviewRequest))
    assert mailer.attempts == 0 and request.email_status is EmailStatus.SKIPPED
    assert "unsubscribed" in request.skip_reason


def test_unsubscribing_covers_every_record_with_the_same_email(settings, factory):
    add_request(factory, qb_id="C1", email="Ali@Example.com", invoice="I1")
    add_request(factory, qb_id="C2", email="ali@example.com", invoice="I2")
    with factory() as session:
        first = session.scalar(select(Customer).where(Customer.qb_customer_id == "C1"))
        assert apply_unsubscribe(session, first) == 2
        assert apply_unsubscribe(session, first) == 0  # repeating changes nothing
        session.commit()
    assert len(events(factory, "unsubscribed")) == 1


# --- the web side -----------------------------------------------------------------


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings, start_background_jobs=False)) as client:
        yield client


def seed_customer(client):
    factory = client.app.state.session_factory
    add_request(factory)
    with factory() as session:
        return session.scalar(select(Customer)).id


def test_run_endpoint_sends_and_the_history_lists_it(client):
    seed_customer(client)
    result = client.post("/emails/run").json()
    assert result["sent"] == 1 and result["status"] == "ok"
    [entry] = client.get("/emails").json()
    assert entry["to"] == "ali@example.com" and entry["kind"] == "initial" and entry["status"] == "sent"
    assert "/unsubscribe/" in entry["body"]
    assert client.get("/emails", params={"kind": "reminder"}).json() == []
    assert client.get("/emails", params={"limit": 0}).status_code == 200


def test_the_link_in_the_email_really_unsubscribes(client, settings):
    cid = seed_customer(client)
    url = unsubscribe_url(settings, cid)
    path = url.removeprefix(settings.base_url)

    page = client.get(path)
    assert page.status_code == 200 and "<button" in page.text
    with client.app.state.session_factory() as session:
        assert session.scalar(select(Customer)).unsubscribed_at is None  # opening the link changes nothing

    done = client.post(path)
    assert done.status_code == 200 and "unsubscribed" in done.text.lower()
    with client.app.state.session_factory() as session:
        assert session.scalar(select(Customer)).unsubscribed_at is not None
    assert "unsubscribed" in client.get(path).text.lower()
    assert client.post("/emails/run").json()["sent"] == 0


@pytest.mark.parametrize("token", ["garbage", "1.deadbeef", "999.deadbeef", "1"])
def test_a_forged_unsubscribe_link_is_refused(client, token):
    seed_customer(client)
    assert client.get(f"/unsubscribe/{token}").status_code == 404
    assert client.post(f"/unsubscribe/{token}").status_code == 404
    with client.app.state.session_factory() as session:
        assert session.scalar(select(Customer)).unsubscribed_at is None


def test_the_unsubscribe_page_escapes_the_token(client):
    response = client.get('/unsubscribe/"><script>x</script>')
    assert "<script>x" not in response.text


def test_health_reports_email_readiness(client):
    assert client.get("/health").json()["email_mode"] == "outbox"


# --- upgrading an older database ----------------------------------------------------


def test_an_old_database_gets_the_new_columns_and_keeps_its_data(tmp_path):
    url = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    engine = make_engine(url)
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE customers (id INTEGER PRIMARY KEY, qb_customer_id VARCHAR(64) NOT NULL UNIQUE, "
            "name VARCHAR(200) NOT NULL, email VARCHAR(320), next_eligible_at DATETIME, "
            "created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)"
        ))
        connection.execute(text(
            "INSERT INTO customers VALUES (1, 'C1', 'Ali', 'ali@example.com', NULL, "
            "'2026-01-01 00:00:00', '2026-01-01 00:00:00')"
        ))
    init_db(engine)
    init_db(engine)  # running twice is harmless
    with engine.connect() as connection:
        columns = {row[1] for row in connection.execute(text("PRAGMA table_info(customers)"))}
        name = connection.execute(text("SELECT name FROM customers")).scalar()
    assert "unsubscribed_at" in columns and name == "Ali"
    engine.dispose()
