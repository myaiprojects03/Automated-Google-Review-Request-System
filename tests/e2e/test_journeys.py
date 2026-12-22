"""Whole-story tests: the scope's completion criteria, the database requirements
(section 3) and the admin interface (section 4), all seen from the dashboard."""

import re
from datetime import timedelta

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from app.models import EmailStatus, ReminderStatus, ReviewRequest, ReviewStatus
from app.timeutil import add_months
from app.web import _fmt_datetime


def day(value) -> str:
    return value.strftime("%d %b %Y")


def queue(page: str, key: str) -> int:
    return int(re.search(rf'data-queue="{key}">(\d+)<', page).group(1))


def kpi(page: str, key: str) -> int:
    return int(re.search(rf'data-kpi="{key}".*?<span data-value>(\d+)</span>', page, re.S).group(1))


# =====================================================================================
# Completion criteria (scope section 10)
# =====================================================================================


def test_completion_criteria_paid_invoice_to_email_reminder_review_and_six_month_suppression(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.paid_invoice(ali)
    assert world.requests() == []  # nothing happens until the system looks

    # 1. a fully paid invoice becomes an email
    world.cycle()
    request = world.req(invoice)
    detail = world.page(f"/dashboard/requests/{request.id}")
    assert "Sent" in detail and f"due {_fmt_datetime(request.reminder_due_at)}" in detail  # 2. reminder scheduled
    assert f"Waiting until {day(add_months(request.initial_email_sent_at, 6))}" in world.page(
        f"/dashboard/customers/{request.customer_id}"
    )

    # 3. the admin confirms the review; the reminder is cancelled
    world.advance(days=3)
    world.review_received(invoice)
    reviewed = world.req(invoice)
    assert reviewed.reminder_status is ReminderStatus.CANCELLED
    assert "Received" in world.page(f"/dashboard/requests/{reviewed.id}")
    free_from = add_months(reviewed.review_received_at, 6)
    assert f"Waiting until {day(free_from)}" in world.page(f"/dashboard/customers/{reviewed.customer_id}")

    world.advance(days=8)
    world.cycle()
    assert len(world.inbox.sent) == 1  # no reminder after the review

    # 4. six months from the review date nobody is asked again; afterwards they can be
    world.advance_to(free_from - timedelta(days=1))
    early = world.paid_invoice(ali)
    world.cycle()
    assert world.req(early).email_status is EmailStatus.SKIPPED
    assert f"next request allowed from {free_from.date().isoformat()}" in world.page("/dashboard/requests")
    assert len(world.inbox.sent) == 1

    world.advance(days=2)
    later = world.paid_invoice(ali)
    world.cycle()
    assert world.req(later).email_status is EmailStatus.SENT
    assert len(world.inbox.sent) == 2


def test_the_path_where_nobody_reviews_ends_with_exactly_one_reminder(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.paid_invoice(ali)
    world.cycle()
    world.advance(days=7, hours=1)
    world.cycle()

    request = world.req(invoice)
    page = world.page(f"/dashboard/requests/{request.id}")
    assert request.reminder_status is ReminderStatus.SENT and f"sent {_fmt_datetime(request.reminder_sent_at)}" in page
    world.advance(days=90)
    world.cycle()
    assert [e.kind for e in world.emails()] == ["initial", "reminder"]


# =====================================================================================
# A busy period: the dashboard agrees with the data (scope section 4)
# =====================================================================================


@pytest.fixture
def busy_period(world):
    """Six paid invoices with every outcome, plus one that is not fully paid."""
    ali = world.customer("Ali Khan", "ali@example.com")
    dana = world.customer("Dana Lee", "dana@example.com")
    lee = world.customer("Lee Chen", "lee@example.com")
    ids = {
        "ali": world.paid_invoice(ali),
        "dana": world.paid_invoice(dana),
        "lee": world.paid_invoice(lee),
        "omar": world.paid_invoice(world.customer("Omar Raza", "omar@")),
        "sara": world.paid_invoice(world.customer("Sara Ahmed", "")),
    }
    world.pay(world.invoice(world.customer("Pam Part", "pam@example.com"), "300.00"), "100.00")  # ignored
    world.cycle()
    world.advance(days=1)
    world.review_received(ids["lee"])  # before the reminder is due, so it is cancelled
    world.advance(days=7)
    world.cycle()  # reminders for Ali and Dana
    world.review_received(ids["ali"])
    world.advance(days=1)
    ids["ali_again"] = world.paid_invoice(ali)  # asked too recently
    world.cycle()
    world.ids = ids
    return world


def test_the_overview_numbers_match_what_really_happened(busy_period):
    world = busy_period
    page = world.page("/dashboard?range=all")
    assert kpi(page, "paid") == 6 and kpi(page, "sent") == 3 and kpi(page, "reminders") == 2
    assert kpi(page, "reviews") == 2 and kpi(page, "skipped") == 3
    assert re.search(r"data-ring>6<", page) and "data-gauge>67%<" in page  # 2 of the 3 people emailed reviewed
    assert queue(page, "customers") == 5 and queue(page, "failed") == 0 and queue(page, "waiting") == 0
    assert queue(page, "reminders_scheduled") == 0  # Ali's and Dana's went out, Lee's was cancelled

    rows = world.requests()
    assert sum(r.email_status is EmailStatus.SENT for r in rows) == 3
    assert sum(r.email_status is EmailStatus.SKIPPED for r in rows) == 3
    assert sum(r.reminder_status is ReminderStatus.SENT for r in rows) == 2
    assert sum(r.review_status is ReviewStatus.RECEIVED for r in rows) == 2


def test_every_dashboard_page_shows_what_the_scope_asks_for(busy_period):
    world = busy_period
    customers = world.page("/dashboard/customers")  # customer list
    for name in ("Ali Khan", "Dana Lee", "Lee Chen", "Omar Raza", "Sara Ahmed"):
        assert name in customers
    assert "Pam Part" not in customers  # never fully paid, so never a request

    requests_page = world.page("/dashboard/requests")  # statuses: email, reminder, review
    for needed in ("Sent", "Skipped", "Cancelled", "Received", "No email address on file", "Invalid email address"):
        assert needed in requests_page, needed
    assert world.page("/dashboard/requests?status=skipped").count("Skipped") >= 3

    history = world.page("/dashboard/emails")  # email request history
    assert history.count("Initial to") == 3 and history.count("Reminder to") == 2

    log = world.page("/dashboard/log?level=problems")  # basic error logs
    assert "Omar Raza" in log or world.ids["omar"] in log
    assert world.ids["sara"] in log

    sent_detail = world.page(f"/dashboard/requests/{world.req(world.ids['dana']).id}")
    assert "Mark review as received" in sent_detail  # the manual confirmation is on offer


def test_the_export_lists_every_request_with_its_outcome(busy_period):
    import csv
    import io

    world = busy_period
    body = world.client.get("/dashboard/requests/export.csv").content.decode("utf-8-sig")
    rows = list(csv.DictReader(io.StringIO(body)))
    assert len(rows) == 6
    by_invoice = {r["Invoice"]: r for r in rows}
    assert by_invoice[world.ids["ali"]]["Review status"] == "received" and by_invoice[world.ids["ali"]]["Reminder status"] == "sent"
    assert by_invoice[world.ids["lee"]]["Reminder status"] == "cancelled"
    assert by_invoice[world.ids["sara"]]["Email status"] == "skipped"
    skipped = list(csv.DictReader(io.StringIO(world.client.get("/dashboard/requests/export.csv?status=skipped").content.decode("utf-8-sig"))))
    assert len(skipped) == 3


# =====================================================================================
# The database (scope section 3)
# =====================================================================================

REQUIRED_FIELDS = {
    "customers": {"qb_customer_id", "name", "email", "next_eligible_at"},  # Customer ID / Name / Email / Next Eligible Date
    "review_requests": {
        "invoice_id", "initial_email_sent_at", "reminder_due_at", "reminder_status", "review_status", "review_received_at",
    },  # Invoice ID / Initial Email Date / Reminder Date / Reminder Status / Review Status / Review Date
}


def test_the_database_holds_every_field_the_scope_lists(world):
    inspector = inspect(world.app.state.engine)
    for table, wanted in REQUIRED_FIELDS.items():
        have = {column["name"] for column in inspector.get_columns(table)}
        assert wanted <= have, f"{table} is missing {wanted - have}"


def test_the_status_values_are_the_ones_the_scope_names():
    assert {s.value for s in ReminderStatus} == {"pending", "sent", "cancelled"}
    assert {s.value for s in ReviewStatus} == {"pending", "received"}


def test_what_quickbooks_provides_is_saved_with_each_request(world):
    ali = world.customer("Ali Khan", "ali@example.com")
    invoice = world.paid_invoice(ali)
    world.cycle()

    request = world.req(invoice)
    assert (request.customer.qb_customer_id, request.customer.name, request.customer.email) == (ali, "Ali Khan", "ali@example.com")
    assert request.invoice_id == invoice and request.payment_date is not None
    assert request.initial_email_sent_at and request.reminder_due_at and request.customer.next_eligible_at


def test_the_database_itself_refuses_a_second_record_for_the_same_invoice(world):
    invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.cycle()
    first = world.req(invoice)

    with world.factory() as session:
        session.add(ReviewRequest(invoice_id=invoice, customer_id=first.customer_id))
        with pytest.raises(IntegrityError):
            session.commit()


def test_the_database_itself_refuses_a_status_the_scope_does_not_allow(world):
    invoice = world.paid_invoice(world.customer("Ali Khan", "ali@example.com"))
    world.cycle()
    with world.factory() as session:
        for column in ("review_status", "reminder_status", "email_status"):
            with pytest.raises(IntegrityError):
                session.execute(text(f"UPDATE review_requests SET {column} = 'maybe' WHERE invoice_id = :i"), {"i": invoice})
                session.commit()
            session.rollback()
