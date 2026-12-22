"""7.10  Failed API / email operations are logged and retried safely.

Plus the things the scope implies around it: the system keeps its place across
a restart, never sends twice after a crash, and does its job with nobody
pressing buttons ("minimal manual intervention").
"""

import time
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import SecretStr
from sqlalchemy.orm import sessionmaker

from app import clock
from app.db import make_engine
from app.mailer import DeliveryError
from app.models import EmailStatus, ReminderStatus
from app.sources.simulated import Simulator
from tests.e2e.smtp_server import USER


def temporary(text="mail server busy"):
    return DeliveryError(text, permanent=False)


def permanent(text="mailbox does not exist"):
    return DeliveryError(text, permanent=True)


def wait_for(condition, timeout=25.0, step=0.2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(step)
    return False


# =====================================================================================
# QuickBooks (the API side)
# =====================================================================================


def test_7_10_a_quickbooks_outage_is_logged_once_and_nothing_is_lost(world):
    invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.break_quickbooks("QuickBooks answered 503 Service Unavailable")

    for _ in range(3):
        world.cycle()

    assert world.inbox.sent == [] and not world.has_request(invoice)
    [problem] = world.log(event="sync_error")  # one entry, not one per attempt
    assert problem.level == "error" and "503" in problem.message
    assert "dot bad\"></span>error" in world.page("/dashboard")  # the system-status card shows it
    flash = world.check()
    assert flash.kind == "error" and "503" in flash.text  # and so does the "check now" button

    world.fix_quickbooks()
    world.cycle()

    assert len(world.inbox.sent) == 1  # the invoice paid during the outage is not forgotten
    assert world.req(invoice).email_status is EmailStatus.SENT
    assert world.log(event="sync_recovered")


def test_7_10_reminders_still_go_out_while_quickbooks_is_down(world):
    invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.cycle()
    world.advance(days=8)
    world.break_quickbooks()

    world.cycle()

    assert world.req(invoice).reminder_status is ReminderStatus.SENT
    assert len(world.inbox.sent) == 2


def test_7_10_a_bug_inside_the_invoice_source_cannot_crash_the_scheduler(world):
    world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.source.failure = ValueError("something unexpected")

    world.cycle()  # must not raise

    [problem] = world.log(event="sync_error")
    assert "ValueError" in problem.message and problem.level == "error"


def test_7_10_a_quickbooks_that_is_not_connected_yet_is_a_warning_not_an_error(world):
    from app.sources.base import SourceNotReady

    world.source.failure = SourceNotReady("QuickBooks is not connected yet")
    world.cycle()
    [entry] = world.log(event="sync_not_ready")
    assert entry.level == "warning" and "not connected" in entry.message


# =====================================================================================
# Mail failures: retried safely, never duplicated
# =====================================================================================


def test_7_10_a_temporary_mail_problem_is_retried_until_it_works_and_sends_exactly_once(world):
    invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.inbox.plan = [temporary("421 try again"), temporary("connection reset")]

    world.cycle()
    request = world.req(invoice)
    assert request.email_status is EmailStatus.PENDING and request.email_attempts == 1
    assert "421" in request.last_error and world.inbox.sent == []
    assert world.log(event="email_retry", level="warning")

    world.advance(days=1)
    world.cycle()
    assert world.req(invoice).email_attempts == 2 and world.inbox.sent == []

    world.advance(days=1)
    world.cycle()  # the third try works
    request = world.req(invoice)
    assert request.email_status is EmailStatus.SENT and request.email_attempts == 3 and request.last_error is None
    assert len(world.inbox.sent) == 1  # exactly one email reached the customer
    assert [e.status for e in world.emails()] == ["failed", "failed", "sent"]  # the whole story is kept
    # the 7 days run from the moment it really went out, not from the payment
    assert request.reminder_due_at == request.initial_email_sent_at + timedelta(days=7)
    assert request.initial_email_sent_at - request.payment_date >= timedelta(days=2)

    world.cycle()
    world.cycle()
    assert len(world.inbox.sent) == 1  # and no more after that


def test_7_10_a_rejected_address_fails_at_once_is_logged_and_never_retried(world):
    invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.inbox.plan = [permanent("550 no such mailbox")]

    for _ in range(3):
        world.cycle()

    request = world.req(invoice)
    assert request.email_status is EmailStatus.FAILED and request.email_attempts == 1
    assert world.inbox.attempts == 1  # trying again cannot help, so it did not
    [entry] = world.log(event="email_failed")
    assert entry.level == "error" and invoice in entry.message and "550" in entry.message
    assert "could not be emailed" in world.page("/dashboard")  # the admin sees it on the home page
    assert invoice in world.page("/dashboard/log?level=problems")


def test_7_10_the_admin_can_queue_a_failed_email_again_and_it_then_goes_out_once(world):
    invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.inbox.plan = [permanent()]
    world.cycle()
    assert world.req(invoice).email_status is EmailStatus.FAILED

    flash = world.retry(invoice)
    world.cycle()

    assert flash.kind == "ok"
    request = world.req(invoice)
    assert request.email_status is EmailStatus.SENT and request.reminder_status is ReminderStatus.PENDING
    assert len(world.inbox.sent) == 1
    assert [e.status for e in world.emails()] == ["failed", "sent"]


def test_7_10_after_the_maximum_number_of_tries_it_gives_up_and_says_so(make_world):
    world = make_world(email_max_attempts=3)
    invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.inbox.plan = [temporary()] * 10

    for _ in range(5):
        world.cycle()

    request = world.req(invoice)
    assert request.email_status is EmailStatus.FAILED and request.email_attempts == 3
    assert world.inbox.attempts == 3  # it stopped trying
    assert len(world.log(event="email_retry")) == 2 and len(world.log(event="email_failed")) == 1


def test_7_10_a_mail_server_that_is_down_is_not_hammered(world):
    invoices = [world.paid_invoice(world.customer(f"Customer {n}", f"c{n}@example.com")) for n in range(3)]
    world.inbox.plan = [temporary("connection refused")]

    world.cycle()

    assert world.inbox.attempts == 1  # one failure was enough to stop this round
    assert [world.req(i).email_attempts for i in invoices] == [1, 0, 0]
    assert all(world.req(i).email_status is EmailStatus.PENDING for i in invoices)

    world.cycle()  # the server is back
    assert sorted(m.to for m in world.inbox.sent) == ["c0@example.com", "c1@example.com", "c2@example.com"]
    assert [world.req(i).email_attempts for i in invoices] == [2, 1, 1]


def test_7_10_one_customers_bad_address_does_not_hold_up_the_others(world):
    bad = world.paid_invoice(world.customer("Customer 0", "c0@example.com"))
    others = [world.paid_invoice(world.customer(f"Customer {n}", f"c{n}@example.com")) for n in (1, 2)]
    world.inbox.plan = [permanent("550 unknown user")]

    world.cycle()

    assert world.req(bad).email_status is EmailStatus.FAILED
    assert all(world.req(i).email_status is EmailStatus.SENT for i in others)


def test_7_10_a_reminder_that_fails_temporarily_is_retried_and_sent_once(world):
    invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.cycle()
    world.advance(days=8)
    world.inbox.plan = [temporary()]

    world.cycle()
    request = world.req(invoice)
    assert request.reminder_status is ReminderStatus.PENDING and request.reminder_attempts == 1
    assert world.log(event="reminder_retry")

    world.cycle()
    world.cycle()
    assert world.req(invoice).reminder_status is ReminderStatus.SENT
    assert [e.kind for e in world.emails(status="sent")] == ["initial", "reminder"]


def test_7_10_a_reminder_to_a_dead_address_is_dropped_without_touching_the_first_email(world):
    invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.cycle()
    world.advance(days=8)
    world.inbox.plan = [permanent("550 mailbox closed")]

    world.cycle()
    world.cycle()

    request = world.req(invoice)
    assert request.email_status is EmailStatus.SENT
    assert request.reminder_status is ReminderStatus.CANCELLED and "Gave up" in request.reminder_note
    assert world.log(event="reminder_failed", level="error")
    assert world.inbox.attempts == 2  # the first email and one reminder attempt, nothing more


# =====================================================================================
# A crash in the middle of sending must never lead to a duplicate
# =====================================================================================


def test_7_10_if_the_app_dies_mid_send_the_email_is_never_sent_again_automatically(world):
    invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.inbox.plan = [RuntimeError("the process was killed")]  # not a mail error: the app itself dies

    world.cycle()  # must not raise
    assert world.log(event="email_error", level="error")

    world.cycle()  # after the "restart"
    request = world.req(invoice)
    assert request.email_status is EmailStatus.FAILED and "not known whether" in request.last_error
    assert world.log(event="email_interrupted", level="error")

    for _ in range(3):
        world.cycle()
    assert world.inbox.sent == [] and world.inbox.attempts == 1  # no automatic second try

    world.retry(invoice)  # a person decides
    world.cycle()
    assert len(world.inbox.sent) == 1


def test_7_10_a_crash_while_sending_a_reminder_cancels_it_instead_of_risking_a_second_one(world):
    invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.cycle()
    world.advance(days=8)
    world.inbox.plan = [RuntimeError("power cut")]
    world.cycle()
    world.cycle()

    request = world.req(invoice)
    assert request.reminder_status is ReminderStatus.CANCELLED and "not known whether" in request.reminder_note
    assert world.log(event="reminder_interrupted")
    world.cycle()
    assert world.inbox.attempts == 2


# =====================================================================================
# The same failures over a real SMTP connection
# =====================================================================================


def test_7_10_smtp_a_temporary_error_from_the_server_is_retried_and_delivered_once(smtp_world):
    invoice = smtp_world.paid_invoice(smtp_world.customer("Ali Khan", "ali@example.com"))
    smtp_world.smtp.plan = ["data451"]  # the server refuses after receiving the message

    smtp_world.cycle()
    request = smtp_world.req(invoice)
    assert request.email_status is EmailStatus.PENDING and "451" in request.last_error
    assert smtp_world.smtp.messages == []

    smtp_world.cycle()
    assert len(smtp_world.smtp.messages) == 1
    assert smtp_world.req(invoice).email_status is EmailStatus.SENT
    assert [e.status for e in smtp_world.emails()] == ["failed", "sent"]


def test_7_10_smtp_a_busy_server_is_tried_again_later(smtp_world):
    invoice = smtp_world.paid_invoice(smtp_world.customer("Ali Khan", "ali@example.com"))
    smtp_world.smtp.plan = ["busy421"]
    smtp_world.cycle()
    assert smtp_world.req(invoice).email_status is EmailStatus.PENDING
    smtp_world.cycle()
    assert smtp_world.req(invoice).email_status is EmailStatus.SENT and len(smtp_world.smtp.messages) == 1


def test_7_10_smtp_a_refused_recipient_is_a_permanent_failure(smtp_world):
    invoice = smtp_world.paid_invoice(smtp_world.customer("Ali Khan", "ali@example.com"))
    smtp_world.smtp.plan = ["rcpt550"]

    smtp_world.cycle()
    smtp_world.cycle()

    request = smtp_world.req(invoice)
    assert request.email_status is EmailStatus.FAILED and request.email_attempts == 1
    assert smtp_world.smtp.messages == []
    assert smtp_world.smtp.connections == 1


def test_7_10_smtp_a_mail_server_that_is_switched_off_is_a_logged_warning_not_a_crash(smtp_world):
    invoice = smtp_world.paid_invoice(smtp_world.customer("Ali Khan", "ali@example.com"))
    smtp_world.smtp.stop()

    smtp_world.cycle()

    request = smtp_world.req(invoice)
    assert request.email_status is EmailStatus.PENDING and "Could not reach the mail server" in request.last_error
    assert smtp_world.log(event="email_retry", level="warning")


def test_7_10_smtp_a_wrong_password_is_reported_clearly_and_nothing_is_sent(make_world, smtp_server):
    world = make_world(
        use_inbox=False, email_mode="smtp", smtp_host="127.0.0.1", smtp_port=smtp_server.port,
        smtp_user=USER, smtp_password=SecretStr("wrong-password"), smtp_from="reviews@acme.test",
    )
    invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))

    world.cycle()

    assert smtp_server.messages == []
    assert "rejected the SMTP login" in world.req(invoice).last_error
    assert world.req(invoice).email_status is EmailStatus.PENDING


# =====================================================================================
# Restarts: the system keeps its place
# =====================================================================================


def test_a_restart_loses_nothing_and_the_reminder_still_goes_out_once(make_world):
    first = make_world()
    invoice = first.paid_invoice(first.customer("Ali Khan", "ali@example.com"))
    first.cycle()
    first.advance(days=3)  # saved with the rest of the data
    first.close()

    clock.reset()  # a new process starts with the real clock...
    second = make_world()  # ...and reads the saved state from the database
    ahead = second.now() - datetime.now(timezone.utc)
    assert timedelta(days=3) - timedelta(minutes=1) < ahead < timedelta(days=3) + timedelta(minutes=1)  # the demo clock came back

    second.cycle()
    assert second.inbox.sent == []  # the first email is not sent again
    second.advance(days=5)
    second.cycle()
    second.cycle()

    assert len(second.inbox.sent) == 1 and "reminder" in second.inbox.sent[0].subject.lower()
    assert second.req(invoice).reminder_status is ReminderStatus.SENT
    assert [e.kind for e in second.emails()] == ["initial", "reminder"]


def test_a_retry_that_was_pending_during_a_restart_is_still_delivered_once(make_world):
    first = make_world()
    invoice = first.paid_invoice(first.customer("Ali Khan", "ali@example.com"))
    first.inbox.plan = [temporary()]
    first.cycle()
    assert first.req(invoice).email_status is EmailStatus.PENDING
    first.close()

    second = make_world()
    second.cycle()
    second.cycle()

    request = second.req(invoice)
    assert request.email_status is EmailStatus.SENT and request.email_attempts == 2
    assert len(second.inbox.sent) == 1 and first.inbox.sent == []


def test_an_invoice_paid_while_the_app_was_off_is_found_on_the_next_start(make_world, settings):
    first = make_world()
    ali = first.customer("Ali Khan", "ali@example.com")
    invoice = first.invoice(ali, "150.00")
    first.close()  # the app is switched off...

    engine = make_engine(settings.database_url)  # ...and the customer pays in QuickBooks meanwhile
    with sessionmaker(engine, expire_on_commit=False)() as session:
        Simulator(session).pay_invoice(invoice)
        session.commit()
    engine.dispose()

    second = make_world()  # switched on again
    second.cycle()

    assert second.req(invoice).email_status is EmailStatus.SENT
    assert [m.to for m in second.inbox.sent] == ["ali@example.com"]


# =====================================================================================
# "Minimal manual intervention": the scheduler does it all by itself
# =====================================================================================


def test_the_background_scheduler_sends_the_email_and_the_reminder_with_nobody_pressing_anything(make_world):
    world = make_world(background_jobs=True, poll_interval_seconds=1)
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.paid_invoice(ali)
    assert world.inbox.sent == []  # nothing has been triggered by hand

    assert wait_for(lambda: len(world.inbox.sent) == 1), "the scheduler never sent the review request"
    assert world.inbox.sent[0].to == "ali@example.com"
    assert world.req(invoice).email_status is EmailStatus.SENT

    world.advance(days=8)  # a week passes
    assert wait_for(lambda: len(world.inbox.sent) == 2), "the scheduler never sent the reminder"
    assert world.req(invoice).reminder_status is ReminderStatus.SENT

    time.sleep(3)  # several more rounds: still no extra emails
    assert len(world.inbox.sent) == 2
