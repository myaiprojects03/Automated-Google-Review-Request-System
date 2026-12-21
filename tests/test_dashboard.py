"""Phase 5: the dashboard pages, the Review Received action, and the tools."""

import csv
import io
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import clock
from app.eligibility import process_pending
from app.emails import run_emails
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
from app.reviews import ActionError, mark_review_received
from app.timeutil import add_months
from tests.test_emails import FakeMailer

NOW = datetime(2026, 12, 21, 9, 30, tzinfo=timezone.utc)


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings, start_background_jobs=False)) as client:
        yield client


@pytest.fixture
def factory(client):
    return client.app.state.session_factory


def csrf_of(client, path="/dashboard/tools"):
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', client.get(path).text).group(1)


def post(client, path, **data):
    return client.post(path, data={"csrf_token": csrf_of(client), **data})


def seed(factory, name="Ali Khan", email="ali@example.com", qb="C1", invoice="I1", sent=True, **fields):
    """A customer with one request. By default it was emailed today with a reminder due in 7 days."""
    with factory() as session:
        customer = session.scalar(select(Customer).where(Customer.qb_customer_id == qb))
        if customer is None:
            customer = Customer(qb_customer_id=qb, name=name, email=email)
            session.add(customer)
            session.flush()
        if sent:
            fields = {
                "email_status": EmailStatus.SENT,
                "initial_email_sent_at": clock.now(),
                "reminder_status": ReminderStatus.PENDING,
                "reminder_due_at": clock.now() + timedelta(days=7),
                **fields,
            }
        request = ReviewRequest(invoice_id=invoice, customer_id=customer.id, payment_date=clock.now(), **fields)
        session.add(request)
        session.commit()
        return request.id


def load(factory, request_id):
    with factory() as session:
        request = session.get(ReviewRequest, request_id)
        request.customer  # load before the session closes
        session.expunge_all()
        return request


# --- every page opens -----------------------------------------------------------------


def test_every_page_opens_on_an_empty_system(client):
    for path in ["/dashboard", "/dashboard/requests", "/dashboard/customers", "/dashboard/emails",
                 "/dashboard/log", "/dashboard/tools"]:
        response = client.get(path)
        assert response.status_code == 200, path
        assert "Log out" in response.text


def test_the_home_address_leads_to_the_dashboard(client):
    response = client.get("/", follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/dashboard"


def test_every_page_opens_with_data(client, factory):
    rid = seed(factory)
    seed(factory, qb="C2", name="Sara", email=None, invoice="I2", sent=False,
         email_status=EmailStatus.SKIPPED, skip_reason="No email address on file")
    seed(factory, qb="C3", name="Omar", invoice="I3", sent=False, email_status=EmailStatus.FAILED, last_error="boom")
    client.post("/emails/run")
    for path in ["/dashboard", "/dashboard/requests", f"/dashboard/requests/{rid}", "/dashboard/customers",
                 "/dashboard/customers/1", "/dashboard/emails", "/dashboard/log", "/dashboard/log?level=problems"]:
        assert client.get(path).status_code == 200, path


def test_missing_records_give_a_clear_not_found(client):
    assert client.get("/dashboard/requests/999").status_code == 404
    assert client.get("/dashboard/customers/999").status_code == 404
    assert client.post("/dashboard/requests/999/review-received",
                       data={"csrf_token": csrf_of(client)}).status_code == 404


# --- overview numbers -----------------------------------------------------------------


def kpi_value(html, key):
    return int(re.search(rf'data-kpi="{key}".*?<span data-value>(\d+)</span>', html, re.S).group(1))


def queue_value(html, key):
    return int(re.search(rf'data-queue="{key}">(\d+)</b>', html).group(1))


def test_overview_counts_match_the_data(client, factory):
    seed(factory, invoice="I1")
    seed(factory, qb="C2", invoice="I2", review_status=ReviewStatus.RECEIVED, review_received_at=clock.now())
    seed(factory, qb="C3", invoice="I3", sent=False, email_status=EmailStatus.SKIPPED, skip_reason="x")
    seed(factory, qb="C4", invoice="I4", sent=False, email_status=EmailStatus.SKIPPED, skip_reason="x")
    seed(factory, qb="C5", invoice="I5", sent=False, email_status=EmailStatus.FAILED)
    seed(factory, qb="C6", invoice="I6", sent=False)
    html = client.get("/dashboard").text
    assert kpi_value(html, "paid") == 6
    assert kpi_value(html, "sent") == 2
    assert kpi_value(html, "skipped") == 2
    assert kpi_value(html, "reviews") == 1
    assert kpi_value(html, "reminders") == 0
    assert queue_value(html, "failed") == 1
    assert queue_value(html, "waiting") == 1
    assert queue_value(html, "reminders_scheduled") == 2
    assert queue_value(html, "customers") == 6


def test_overview_shows_due_reminders_and_unsubscribed(client, factory):
    seed(factory, reminder_due_at=clock.now() - timedelta(hours=1))
    with factory() as session:
        session.scalar(select(Customer)).unsubscribed_at = clock.now()
        session.commit()
    html = client.get("/dashboard").text
    assert queue_value(html, "reminders_due") == 1
    assert queue_value(html, "unsubscribed") == 1


def test_overview_lists_problems_and_flags_failures(client, factory):
    seed(factory, sent=False, email_status=EmailStatus.FAILED, last_error="mail server down")
    with factory() as session:
        session.add(ActivityLog(level="error", event="email_failed", message="Could not send invoice I1"))
        session.commit()
    html = client.get("/dashboard").text
    assert "Could not send invoice I1" in html and "could not be emailed" in html


def test_the_demo_clock_is_flagged_on_every_page(client):
    assert "Demo clock" not in client.get("/dashboard").text
    clock.advance(timedelta(days=30))
    page = client.get("/dashboard/requests").text
    assert "Demo clock" in page and "30 day(s) ahead" in page  # a whole number, not "30.0"


# --- lists: filters, search, paging -----------------------------------------------------


def test_requests_filter_by_status(client, factory):
    seed(factory, name="Sent Sam", qb="C1", invoice="I1")
    seed(factory, name="Skipped Sue", qb="C2", invoice="I2", sent=False, email_status=EmailStatus.SKIPPED, skip_reason="x")
    seed(factory, name="Failed Fay", qb="C3", invoice="I3", sent=False, email_status=EmailStatus.FAILED)
    seed(factory, name="Reviewed Rae", qb="C4", invoice="I4", review_status=ReviewStatus.RECEIVED, review_received_at=clock.now())
    for status, expected, absent in [
        ("sent", {"Sent Sam", "Reviewed Rae"}, {"Skipped Sue", "Failed Fay"}),
        ("skipped", {"Skipped Sue"}, {"Sent Sam", "Failed Fay"}),
        ("failed", {"Failed Fay"}, {"Sent Sam"}),
        ("reviewed", {"Reviewed Rae"}, {"Sent Sam", "Skipped Sue"}),
    ]:
        html = client.get("/dashboard/requests", params={"status": status}).text
        assert all(name in html for name in expected), status
        assert not any(name in html for name in absent), status


def test_requests_search_by_name_email_and_invoice(client, factory):
    seed(factory, name="Alice Wong", email="alice@shop.test", qb="C1", invoice="INV-100")
    seed(factory, name="Bob Stone", email="bob@mill.test", qb="C2", invoice="INV-200")
    for term, found, missing in [("alice", "Alice Wong", "Bob Stone"), ("MILL.test", "Bob Stone", "Alice Wong"),
                                 ("inv-200", "Bob Stone", "Alice Wong")]:
        html = client.get("/dashboard/requests", params={"q": term}).text
        assert found in html and missing not in html, term


def test_search_treats_percent_and_underscore_literally(client, factory):
    seed(factory, name="Pat 100% Plumbing", qb="C1", invoice="I1")
    seed(factory, name="Pat Plain", qb="C2", invoice="I2")
    seed(factory, name="Underscore_Co", qb="C3", invoice="I3")
    seed(factory, name="UnderscoreXCo", qb="C4", invoice="I4")
    html = client.get("/dashboard/requests", params={"q": "%"}).text
    assert "Pat 100% Plumbing" in html and "Pat Plain" not in html
    html = client.get("/dashboard/customers", params={"q": "_"}).text
    assert "Underscore_Co" in html and "UnderscoreXCo" not in html


def test_bad_filter_values_are_refused_not_crashed(client):
    assert client.get("/dashboard/requests", params={"status": "hacked"}).status_code == 422
    assert client.get("/dashboard/emails", params={"kind": "x"}).status_code == 422
    assert client.get("/dashboard/log", params={"level": "x"}).status_code == 422
    assert client.get("/dashboard/requests", params={"q": "x" * 500}).status_code == 422
    assert client.get("/dashboard/requests", params={"page": "abc"}).status_code == 422


def test_paging_splits_long_lists_and_clamps_odd_page_numbers(client, factory):
    for n in range(60):
        seed(factory, name=f"Customer {n:02d}", qb=f"C{n}", invoice=f"I{n}")
    first = client.get("/dashboard/requests").text
    assert "page 1 of 3" in first and "Customer 59" in first and "Customer 34" not in first
    assert "Older" in first and "Newer" not in first
    last = client.get("/dashboard/requests", params={"page": 3}).text
    assert "Customer 00" in last and "Older" not in last
    assert "page 3 of 3" in client.get("/dashboard/requests", params={"page": 999}).text
    assert "page 1 of 3" in client.get("/dashboard/requests", params={"page": 0}).text
    assert "page 1 of 3" in client.get("/dashboard/requests", params={"page": -5}).text
    # the filter survives the page links
    assert "status=sent" in client.get("/dashboard/requests", params={"status": "sent"}).text


def test_customer_list_shows_standing(client, factory):
    seed(factory, name="Waiting Wendy", qb="C1", invoice="I1")
    seed(factory, name="Fresh Fred", qb="C2", invoice="I2", sent=False)
    seed(factory, name="Gone Gina", qb="C3", invoice="I3")
    with factory() as session:
        session.scalar(select(Customer).where(Customer.qb_customer_id == "C1")).next_eligible_at = clock.now() + timedelta(days=90)
        session.scalar(select(Customer).where(Customer.qb_customer_id == "C3")).unsubscribed_at = clock.now()
        session.commit()
    html = client.get("/dashboard/customers").text
    assert "Waiting until" in html and "Eligible" in html and "Unsubscribed" in html


def test_customer_page_shows_history_and_same_email_records(client, factory):
    seed(factory, name="Ali Khan", email="ali@example.com", qb="C1", invoice="I1")
    seed(factory, name="Ali K.", email="ALI@example.com", qb="C2", invoice="I2", sent=False)
    html = client.get("/dashboard/customers/1").text
    assert "I1" in html and "Ali K." in html and "treated as one person" in html


# --- nothing typed by a customer can run as code -------------------------------------------


EVIL = '<script>alert("x")</script><img src=x onerror=alert(1)>'


def test_customer_supplied_text_is_always_escaped(client, factory):
    rid = seed(factory, name=EVIL, email="a@example.com", invoice="I<b>1")
    with factory() as session:
        session.add(ActivityLog(level="warning", event="x", message=EVIL))
        session.add(EmailLog(review_request_id=rid, kind="initial", mode="outbox", recipient="a@example.com",
                             subject=EVIL, body_text=EVIL, body_html=EVIL, status="sent"))
        session.commit()
    for path in ["/dashboard", "/dashboard/requests", f"/dashboard/requests/{rid}", "/dashboard/customers",
                 "/dashboard/customers/1", "/dashboard/emails", "/dashboard/log"]:
        html = client.get(path).text
        assert "<script>alert" not in html and "<img src=x" not in html, path
    assert "&lt;script&gt;" in client.get("/dashboard/customers").text


def test_search_text_and_flash_messages_are_escaped(client):
    html = client.get("/dashboard/requests", params={"q": '"><script>alert(1)</script>'}).text
    assert "<script>alert(1)" not in html
    response = post(client, "/dashboard/tools/sim/customer", name="<b>x</b>", email="")
    assert "<b>x</b>" not in response.text


def test_a_forged_flash_message_is_ignored(client):
    client.cookies.set("flash", "eyJrIjoib2siLCJ0IjoiSEFDS0VEIn0=.deadbeef")
    assert "HACKED" not in client.get("/dashboard").text


# --- Review Received -----------------------------------------------------------------------


def test_marking_a_review_records_everything_the_scope_asks_for(client, factory):
    rid = seed(factory)
    response = post(client, f"/dashboard/requests/{rid}/review-received", received_on=clock.now().date().isoformat())
    assert response.status_code == 200 and "Review recorded" in response.text

    request = load(factory, rid)
    assert request.review_status is ReviewStatus.RECEIVED  # status changed
    assert request.review_received_at is not None  # date stored
    assert request.reminder_status is ReminderStatus.CANCELLED  # reminder cancelled
    assert request.reminder_note == "Review received"
    # suppressed for six calendar months from the review date
    due = request.review_received_at
    expected_month = (due.month - 1 + 6) % 12 + 1
    assert request.customer.next_eligible_at.month == expected_month
    assert request.customer.next_eligible_at > due + timedelta(days=170)
    with factory() as session:
        assert session.scalar(select(ActivityLog).where(ActivityLog.event == "review_received"))


def test_the_confirmation_only_mentions_the_reminder_when_it_was_really_cancelled(client, factory):
    waiting = seed(factory, invoice="I1")  # reminder still to come
    gone_out = seed(factory, qb="C2", invoice="I2", reminder_status=ReminderStatus.SENT, reminder_sent_at=clock.now())
    assert "reminder was cancelled" in post(client, f"/dashboard/requests/{waiting}/review-received", received_on="").text
    assert "reminder" not in post(client, f"/dashboard/requests/{gone_out}/review-received", received_on="").text.split("Review recorded.")[1].split("</div>")[0]


def test_the_review_date_is_what_counts_not_the_click_date(client, factory):
    rid = seed(factory)
    clock.advance(timedelta(days=10))
    day = (clock.now() - timedelta(days=3)).date()
    post(client, f"/dashboard/requests/{rid}/review-received", received_on=day.isoformat())
    request = load(factory, rid)
    assert request.review_received_at.date() == day
    # exactly six calendar months after the review date, not after the click
    assert request.customer.next_eligible_at.date() == add_months(request.review_received_at, 6).date()
    assert request.customer.next_eligible_at.date() != add_months(clock.now(), 6).date()


def test_a_blank_date_means_today(client, factory):
    rid = seed(factory)
    post(client, f"/dashboard/requests/{rid}/review-received", received_on="")
    assert load(factory, rid).review_received_at.date() == clock.now().date()


def test_a_future_date_is_refused_and_nothing_changes(client, factory):
    rid = seed(factory)
    tomorrow = (clock.now() + timedelta(days=1)).date().isoformat()
    response = post(client, f"/dashboard/requests/{rid}/review-received", received_on=tomorrow)
    assert "cannot be in the future" in response.text
    request = load(factory, rid)
    assert request.review_status is ReviewStatus.PENDING and request.reminder_status is ReminderStatus.PENDING
    assert request.customer.next_eligible_at is None


def test_a_date_before_the_payment_is_refused(client, factory):
    rid = seed(factory)
    old = (clock.now() - timedelta(days=5)).date().isoformat()
    assert "before the invoice was paid" in post(client, f"/dashboard/requests/{rid}/review-received", received_on=old).text
    assert load(factory, rid).review_status is ReviewStatus.PENDING


@pytest.mark.parametrize("junk", ["yesterday", "2026-13-45", "21/12/2026", "0000-00-00", "<script>"])
def test_an_invalid_date_is_refused(client, factory, junk):
    rid = seed(factory)
    assert "not a valid date" in post(client, f"/dashboard/requests/{rid}/review-received", received_on=junk).text
    assert load(factory, rid).review_status is ReviewStatus.PENDING


def test_marking_twice_changes_nothing_the_second_time(client, factory):
    rid = seed(factory)
    day = clock.now().date()
    post(client, f"/dashboard/requests/{rid}/review-received", received_on=day.isoformat())
    first = load(factory, rid).review_received_at
    clock.advance(timedelta(days=20))
    response = post(client, f"/dashboard/requests/{rid}/review-received", received_on=clock.now().date().isoformat())
    assert "already marked" in response.text
    assert load(factory, rid).review_received_at == first
    with factory() as session:
        assert len(session.scalars(select(ActivityLog).where(ActivityLog.event == "review_received")).all()) == 1


@pytest.mark.parametrize("fields", [
    {"sent": False},
    {"sent": False, "email_status": EmailStatus.SKIPPED, "skip_reason": "x"},
    {"sent": False, "email_status": EmailStatus.FAILED},
])
def test_only_a_request_that_was_emailed_can_be_marked(client, factory, fields):
    rid = seed(factory, **fields)
    response = post(client, f"/dashboard/requests/{rid}/review-received", received_on="")
    assert "only be marked as received for a request that was emailed" in response.text
    assert load(factory, rid).review_status is ReviewStatus.PENDING


def test_the_button_only_shows_when_it_can_be_used(client, factory):
    sent = seed(factory, invoice="I1")
    skipped = seed(factory, qb="C2", invoice="I2", sent=False, email_status=EmailStatus.SKIPPED, skip_reason="x")
    assert "Mark review as received" in client.get(f"/dashboard/requests/{sent}").text
    assert "Mark review as received" not in client.get(f"/dashboard/requests/{skipped}").text
    post(client, f"/dashboard/requests/{sent}/review-received", received_on="")
    assert "Mark review as received" not in client.get(f"/dashboard/requests/{sent}").text


def test_an_already_sent_reminder_stays_sent(factory, settings, client):
    rid = seed(factory, reminder_status=ReminderStatus.SENT, reminder_sent_at=clock.now())
    post(client, f"/dashboard/requests/{rid}/review-received", received_on="")
    assert load(factory, rid).reminder_status is ReminderStatus.SENT


def test_a_longer_existing_waiting_period_is_not_shortened(client, factory):
    rid = seed(factory)
    far = clock.now() + timedelta(days=400)
    with factory() as session:
        session.scalar(select(Customer)).next_eligible_at = far
        session.commit()
    post(client, f"/dashboard/requests/{rid}/review-received", received_on="")
    assert load(factory, rid).customer.next_eligible_at == far


def test_the_other_record_with_the_same_email_is_suppressed_too(client, factory):
    rid = seed(factory, qb="C1", email="ali@example.com", invoice="I1")
    seed(factory, qb="C2", email="ali@example.com", name="Ali again", invoice="I2", sent=False)
    post(client, f"/dashboard/requests/{rid}/review-received", received_on="")
    with factory() as session:
        other = session.scalar(select(Customer).where(Customer.qb_customer_id == "C2"))
        assert other.next_eligible_at is not None


def test_marking_stops_the_reminder_from_going_out(client, factory, settings):
    rid = seed(factory)
    post(client, f"/dashboard/requests/{rid}/review-received", received_on="")
    clock.advance(timedelta(days=9))
    mailer = FakeMailer()
    run_emails(settings, factory, mailer)
    assert mailer.attempts == 0 and load(factory, rid).reminder_status is ReminderStatus.CANCELLED


def test_marking_blocks_new_requests_for_six_months_then_allows_them(client, factory, settings):
    rid = seed(factory)
    post(client, f"/dashboard/requests/{rid}/review-received", received_on="")

    clock.advance(timedelta(days=120))  # four months later the customer pays again
    new = seed(factory, invoice="I2", sent=False)
    with factory() as session:
        result = process_pending(session, settings)
        session.commit()
        blocked = session.get(ReviewRequest, new)
    assert new not in result.eligible_ids and blocked.email_status is EmailStatus.SKIPPED
    assert "review" in blocked.skip_reason.lower() or "next request allowed" in blocked.skip_reason

    clock.advance(timedelta(days=80))  # now more than six months after the review
    later = seed(factory, invoice="I3", sent=False)
    with factory() as session:
        result = process_pending(session, settings)
        session.commit()
    assert later in result.eligible_ids


def test_mark_review_received_can_be_called_directly(factory, settings):
    rid = seed(factory)
    with factory() as session:
        request = session.get(ReviewRequest, rid)
        assert mark_review_received(session, request, settings) is True
        assert mark_review_received(session, request, settings) is False
        session.commit()
    with factory() as session:
        pending = session.get(ReviewRequest, seed(factory, invoice="I9", sent=False))
        with pytest.raises(ActionError):
            mark_review_received(session, pending, settings)


# --- retrying a failed email ---------------------------------------------------------------


def test_a_failed_email_can_be_queued_again_and_is_then_sent(client, factory):
    rid = seed(factory, sent=False, email_status=EmailStatus.FAILED, email_attempts=5, last_error="server down")
    html = client.get(f"/dashboard/requests/{rid}").text
    assert "Email failed" in html and "Queue for another try" in html and "Check before retrying" not in html
    assert "Queued again" in post(client, f"/dashboard/requests/{rid}/retry").text
    request = load(factory, rid)
    assert request.email_status is EmailStatus.PENDING and request.email_attempts == 0
    assert client.post("/emails/run").json()["sent"] == 1
    assert load(factory, rid).email_status is EmailStatus.SENT


def test_retry_warns_when_the_outcome_of_the_first_try_is_unknown(client, factory):
    rid = seed(factory, sent=False, email_status=EmailStatus.FAILED,
               last_error="Interrupted while sending, so it is not known whether the email was delivered.")
    assert "Check before retrying" in client.get(f"/dashboard/requests/{rid}").text


def test_only_failed_requests_can_be_retried(client, factory):
    rid = seed(factory)
    assert "Only a request whose email failed" in post(client, f"/dashboard/requests/{rid}/retry").text
    assert load(factory, rid).email_status is EmailStatus.SENT


def test_actions_need_the_form_token(client, factory):
    rid = seed(factory)
    assert client.post(f"/dashboard/requests/{rid}/review-received", data={"received_on": ""}).status_code == 403
    assert load(factory, rid).review_status is ReviewStatus.PENDING


# --- tools -----------------------------------------------------------------------------------


def test_run_now_buttons_report_what_happened(client, factory):
    assert "Sync:" in post(client, "/dashboard/tools/sync").text
    seed(factory, sent=False)
    assert "1 sent" in post(client, "/dashboard/tools/emails").text
    assert client.get("/dashboard/emails").text.count("ali@example.com") >= 1


def test_the_simulator_can_be_driven_from_the_dashboard(client):
    assert "Created customer Ann" in post(client, "/dashboard/tools/sim/customer", name="Ann", email="ann@example.com").text
    assert "Created invoice SIM-I1" in post(client, "/dashboard/tools/sim/invoice", customer_id="SIM-C1", amount="75.50").text
    assert "Payment recorded" in post(client, "/dashboard/tools/sim/pay", invoice_id="SIM-I1", amount="").text
    html = client.get("/dashboard/tools").text
    assert "Paid" in html and "SIM-I1" in html
    assert "1 new paid invoice" in post(client, "/dashboard/tools/sync").text
    assert "1 sent" in post(client, "/dashboard/tools/emails").text
    assert "Ann" in client.get("/dashboard/requests").text


def test_partial_payment_replay_and_void_never_queue_a_wrong_request(client, factory):
    post(client, "/dashboard/tools/sim/customer", name="Ann", email="ann@example.com")
    post(client, "/dashboard/tools/sim/invoice", customer_id="SIM-C1", amount="100")
    post(client, "/dashboard/tools/sim/invoice", customer_id="SIM-C1", amount="30")

    post(client, "/dashboard/tools/sim/pay", invoice_id="SIM-I1", amount="40")  # only part paid
    assert "Partly paid" in client.get("/dashboard/tools").text
    assert "0 new paid invoice" in post(client, "/dashboard/tools/sync").text

    post(client, "/dashboard/tools/sim/pay", invoice_id="SIM-I1", amount="")  # the rest
    assert "1 new paid invoice" in post(client, "/dashboard/tools/sync").text

    assert "Replayed" in post(client, "/dashboard/tools/sim/touch", invoice_id="SIM-I1").text
    assert "0 new paid invoice" in post(client, "/dashboard/tools/sync").text  # no duplicate

    assert "Invoice voided" in post(client, "/dashboard/tools/sim/void", invoice_id="SIM-I2").text
    assert "0 new paid invoice" in post(client, "/dashboard/tools/sync").text  # voided is not paid
    with factory() as session:
        assert len(session.scalars(select(ReviewRequest)).all()) == 1


@pytest.mark.parametrize("amount", ["abc", "NaN", "Infinity", "-5", "0", "1.234", "1e999", "99999999", "", " "])
def test_bad_amounts_give_a_message_not_an_error(client, amount):
    post(client, "/dashboard/tools/sim/customer", name="Ann", email="a@example.com")
    response = post(client, "/dashboard/tools/sim/invoice", customer_id="SIM-C1", amount=amount)
    assert response.status_code == 200
    assert "amount" in response.text.lower() and "Created invoice" not in response.text


def test_bad_simulator_input_gives_a_message_not_an_error(client):
    for path, data in [
        ("/dashboard/tools/sim/customer", {"name": ""}),
        ("/dashboard/tools/sim/invoice", {"customer_id": "SIM-C99", "amount": "5"}),
        ("/dashboard/tools/sim/invoice", {"customer_id": "{0}", "amount": "5"}),
        ("/dashboard/tools/sim/pay", {"invoice_id": "SIM-I99", "amount": ""}),
        ("/dashboard/tools/sim/pay", {"invoice_id": "{x}", "amount": "abc"}),
        ("/dashboard/tools/sim/void", {"invoice_id": "nonsense"}),
        ("/dashboard/tools/sim/touch", {"invoice_id": ""}),
        ("/dashboard/tools/sim/customer-email", {"customer_id": "SIM-C5", "email": "a@b.c"}),
    ]:
        assert post(client, path, **data).status_code == 200, (path, data)


@pytest.mark.parametrize("days", ["0", "-3", "1001", "abc"])
def test_a_bad_clock_jump_is_refused(client, days):
    response = client.post("/dashboard/tools/sim/clock-advance", data={"csrf_token": csrf_of(client), "days": days})
    assert response.status_code in (200, 422)
    assert clock.get_offset() == timedelta(0)


def test_the_clock_can_jump_forward_and_reset(client):
    assert "moved forward 30" in post(client, "/dashboard/tools/sim/clock-advance", days="30").text
    assert clock.get_offset() == timedelta(days=30)
    assert "Demo clock" in client.get("/dashboard").text
    post(client, "/dashboard/tools/sim/clock-reset")
    assert clock.get_offset() == timedelta(0)


def test_the_whole_story_from_the_dashboard(client, factory, settings):
    """Pay -> email -> 7 days -> reminder -> 'review received' -> blocked for six months."""
    post(client, "/dashboard/tools/sim/customer", name="Ann Lee", email="ann@example.com")
    post(client, "/dashboard/tools/sim/invoice", customer_id="SIM-C1", amount="200")
    post(client, "/dashboard/tools/sim/pay", invoice_id="SIM-I1", amount="")
    post(client, "/dashboard/tools/sync")
    post(client, "/dashboard/tools/emails")
    request = load(factory, 1)
    assert request.email_status is EmailStatus.SENT and request.reminder_status is ReminderStatus.PENDING

    post(client, "/dashboard/tools/sim/clock-advance", days="8")
    post(client, "/dashboard/tools/emails")
    assert load(factory, 1).reminder_status is ReminderStatus.SENT

    post(client, "/dashboard/requests/1/review-received", received_on="")
    assert load(factory, 1).review_status is ReviewStatus.RECEIVED

    post(client, "/dashboard/tools/sim/invoice", customer_id="SIM-C1", amount="50")
    post(client, "/dashboard/tools/sim/pay", invoice_id="SIM-I2", amount="")
    post(client, "/dashboard/tools/sync")
    second = load(factory, 2)
    assert second.email_status is EmailStatus.SKIPPED

    with factory() as session:
        kinds = [e.kind for e in session.scalars(select(EmailLog).order_by(EmailLog.id))]
    assert kinds == ["initial", "reminder"]


# --- sandbox mode ----------------------------------------------------------------------------


@pytest.fixture
def sandbox_client(settings):
    sandbox = settings.model_copy(update={"qb_mode": "sandbox"})
    with TestClient(create_app(sandbox, start_background_jobs=False), follow_redirects=False) as client:
        yield client


def test_sandbox_mode_shows_the_connection_not_the_simulator(sandbox_client):
    html = sandbox_client.get("/dashboard/tools").text
    assert "QuickBooks connection" in html and "Simulated QuickBooks" not in html
    assert "Connect to QuickBooks" in html


def test_simulator_actions_do_not_exist_in_sandbox_mode(sandbox_client):
    token = csrf_of(sandbox_client)
    for path in ["customer", "invoice", "pay", "clock-advance", "clock-reset", "void", "touch"]:
        response = sandbox_client.post(f"/dashboard/tools/sim/{path}", data={"csrf_token": token, "days": "5"})
        assert response.status_code == 404, path
    assert sandbox_client.get("/sim/state").status_code == 404


def test_disconnecting_from_the_dashboard(sandbox_client):
    token = csrf_of(sandbox_client)
    assert sandbox_client.post("/dashboard/tools/qb-disconnect", data={"csrf_token": token}).status_code == 303
    assert sandbox_client.post("/dashboard/tools/qb-disconnect").status_code == 403


def test_disconnect_does_not_exist_in_simulated_mode(client):
    assert client.post("/dashboard/tools/qb-disconnect", data={"csrf_token": csrf_of(client)}).status_code == 404


# --- the redesigned overview ------------------------------------------------------------------


@pytest.mark.parametrize("key", ["7", "30", "90", "all"])
def test_every_period_opens_and_is_marked_as_chosen(client, factory, key):
    seed(factory)
    page = client.get(f"/dashboard?range={key}")
    assert page.status_code == 200
    assert re.search(rf'href="/dashboard\?range={key}" class="on"', page.text)
    assert page.text.count('class="on"') == 1


@pytest.mark.parametrize("junk", ["1", "forever", "-5", "<script>", "30 ", ""])
def test_an_unknown_period_is_refused_not_guessed(client, junk):
    assert client.get("/dashboard", params={"range": junk}).status_code == 422


def test_the_period_changes_what_is_counted(client, factory):
    seed(factory, invoice="NEW")
    old = seed(factory, qb="C2", invoice="OLD")
    with factory() as session:
        session.get(ReviewRequest, old).payment_date = clock.now() - timedelta(days=45)
        session.commit()
    assert kpi_value(client.get("/dashboard?range=7").text, "paid") == 1
    assert kpi_value(client.get("/dashboard?range=90").text, "paid") == 2
    assert kpi_value(client.get("/dashboard?range=all").text, "paid") == 2


def test_the_empty_overview_has_no_broken_charts(client):
    page = client.get("/dashboard").text
    assert "Nothing was skipped in this period" in page and "No emails were sent in this period" in page
    assert "No requests were sent in this period" in page
    assert re.search(r"nan|inf(?:inity)?\b", re.sub(r"[^<>]*Infinity[^<>]*", "", page), re.I) is None


def test_every_chart_describes_itself_for_screen_readers(client, factory):
    seed(factory)
    page = client.get("/dashboard").text
    assert page.count('role="img"') >= 8  # five sparklines, bars, line, gauge, ring
    assert "Review requests sent, last 30 days" in page


def test_the_overview_charts_show_the_real_numbers(client, factory):
    seed(factory, invoice="I1")
    seed(factory, qb="C2", invoice="I2", review_status=ReviewStatus.RECEIVED, review_received_at=clock.now())
    page = client.get("/dashboard").text
    assert "1 of 2 people who were sent a request left a review" in page
    assert re.search(r"data-gauge>50%<", page)
    assert re.search(r"data-ring>2<", page)


def test_the_skip_reason_bars_are_grouped_and_ranked(client, factory):
    for n, why in enumerate(["No email address on file"] * 2 + ["Customer has unsubscribed from review emails"], start=1):
        seed(factory, qb=f"C{n}", invoice=f"I{n}", sent=False, email_status=EmailStatus.SKIPPED, skip_reason=why)
    page = client.get("/dashboard").text
    assert re.search(r'data-reason="No email address".*?2 · 67%', page, re.S)
    assert re.search(r'data-reason="Unsubscribed".*?1 · 33%', page, re.S)


def test_the_search_box_goes_to_the_request_list(client, factory):
    seed(factory, name="Ali Khan")
    seed(factory, name="Dana Lee", email="dana@example.com", qb="C2", invoice="I2")
    page = client.get("/dashboard").text
    assert 'action="/dashboard/requests"' in page and 'name="q"' in page
    found = client.get("/dashboard/requests", params={"q": "dana"}).text
    assert "Dana Lee" in found and "Ali Khan" not in found


def test_the_greeting_matches_the_time_of_day(client, monkeypatch):
    from app import web

    class Morning:
        @staticmethod
        def now():
            return datetime(2026, 1, 1, 8)

    monkeypatch.setattr(web, "datetime", Morning)
    assert "Good morning, Admin" in client.get("/dashboard").text


# --- the bell -----------------------------------------------------------------------------------


def log(factory, level, age_days=0):
    from app.models import ActivityLog

    with factory() as session:
        session.add(ActivityLog(level=level, event="x", message="something", created_at=clock.now() - timedelta(days=age_days)))
        session.commit()


def test_the_bell_is_quiet_when_there_is_nothing_to_look_at(client, factory):
    log(factory, "info")
    log(factory, "warning", age_days=30)  # too old to matter
    page = client.get("/dashboard").text
    assert "No recent warnings or errors" in page and 'class="badge"' not in page


@pytest.mark.parametrize("level", ["warning", "error"])
def test_the_bell_shows_a_red_dot_for_recent_problems(client, factory, level):
    log(factory, level)
    log(factory, level, age_days=2)
    page = client.get("/dashboard/customers").text  # on every page, not just the overview
    assert 'class="badge"' in page and "2 in the last 7 days" in page


def test_the_login_page_has_no_navigation_or_bell(client):
    client.cookies.clear()
    page = client.get("/login").text
    assert 'class="pills"' not in page and 'class="badge"' not in page and "Log out" not in page


# --- the export -------------------------------------------------------------------------------------


def rows_of(response):
    return list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))


def test_the_export_is_a_spreadsheet_download(client, factory):
    seed(factory)
    response = client.get("/dashboard/requests/export.csv")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"].startswith('attachment; filename="review-requests-')
    assert response.content.startswith(b"\xef\xbb\xbf")  # Excel reads it as UTF-8
    rows = rows_of(response)
    assert rows[0][:3] == ["Invoice", "Customer", "Email"] and len(rows) == 2
    assert rows[1][:3] == ["I1", "Ali Khan", "ali@example.com"] and rows[1][4] == "sent"


def test_the_export_is_not_confused_with_a_request_id(client):
    assert client.get("/dashboard/requests/export.csv").status_code == 200
    assert client.get("/dashboard/requests/export").status_code == 422  # still an ID, so not a number


def test_the_export_follows_the_same_filters_as_the_list(client, factory):
    seed(factory, name="Ali Khan", invoice="I1")
    seed(factory, qb="C2", name="Dana Lee", email="dana@example.com", invoice="I2", sent=False,
         email_status=EmailStatus.SKIPPED, skip_reason="No email address on file")
    assert [r[0] for r in rows_of(client.get("/dashboard/requests/export.csv"))[1:]] == ["I1", "I2"]
    assert [r[0] for r in rows_of(client.get("/dashboard/requests/export.csv?status=skipped"))[1:]] == ["I2"]
    assert [r[0] for r in rows_of(client.get("/dashboard/requests/export.csv?q=ali"))[1:]] == ["I1"]
    assert rows_of(client.get("/dashboard/requests/export.csv?status=failed"))[1:] == []
    assert client.get("/dashboard/requests/export.csv?status=bogus").status_code == 422


@pytest.mark.parametrize("evil", ["=HYPERLINK(\"http://evil\")", "+1+1", "-2+3", "@SUM(A1)", "\tcmd"])
def test_a_spreadsheet_formula_in_customer_data_is_defused(client, factory, evil):
    seed(factory, name=evil)
    cell = rows_of(client.get("/dashboard/requests/export.csv"))[1][1]
    assert cell == "'" + evil  # shown as plain text, never run


def test_ordinary_text_in_the_export_is_left_alone(client, factory):
    seed(factory, name="Zoë O'Brien, Jr.")
    assert rows_of(client.get("/dashboard/requests/export.csv"))[1][1] == "Zoë O'Brien, Jr."


def test_the_export_has_the_review_and_reminder_columns(client, factory):
    seed(factory, review_status=ReviewStatus.RECEIVED, review_received_at=NOW, skip_reason=None)
    header, row = rows_of(client.get("/dashboard/requests/export.csv"))
    record = dict(zip(header, row))
    assert record["Review status"] == "received" and record["Review received"] == "2026-12-21 09:30"
    assert record["Reminder status"] == "pending" and record["Reminder due"]


# --- the stylesheet ------------------------------------------------------------------------------------


def test_the_stylesheet_is_served_and_pages_link_to_it(client):
    css = client.get("/static/dashboard.css")
    assert css.status_code == 200 and css.headers["content-type"].startswith("text/css")
    assert css.headers["cache-control"] == "no-cache"
    assert 'href="/static/dashboard.css"' in client.get("/dashboard").text


def test_the_stylesheet_is_public_but_contains_no_secrets(settings, client):
    client.cookies.clear()
    css = client.get("/static/dashboard.css")
    assert css.status_code == 200  # the login page needs it before anyone is signed in
    assert settings.admin_password.get_secret_value() not in css.text and "secret" not in css.text.lower()


def test_the_static_folder_cannot_be_used_to_read_other_files(client):
    for path in ["/static/../main.py", "/static/..%2fmain.py", "/static/%2e%2e/auth.py", "/static/"]:
        assert client.get(path).status_code in (400, 404)
