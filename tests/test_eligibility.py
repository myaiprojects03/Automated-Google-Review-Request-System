"""The eligibility rules: who may be emailed, and why a request is skipped."""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app import clock
from app.eligibility import process_pending
from app.main import create_app
from app.models import (
    ActivityLog,
    Customer,
    EmailStatus,
    ReminderStatus,
    ReviewRequest,
    ReviewStatus,
)
from app.sources.simulated import SimulatedSource, Simulator, customer_ref, invoice_ref
from app.sync import run_sync

NOW = datetime(2026, 12, 21, 9, 30, tzinfo=timezone.utc)


def at(year, month, day):
    return datetime(year, month, day, 9, 30, tzinfo=timezone.utc)


@pytest.fixture
def factory(engine):
    return sessionmaker(engine, expire_on_commit=False)


def add_customer(session, qb_id="C1", name="Ali Khan", email="ali@example.com", next_eligible_at=None):
    customer = Customer(qb_customer_id=qb_id, name=name, email=email, next_eligible_at=next_eligible_at)
    session.add(customer)
    session.flush()
    return customer


def add_request(session, customer, invoice_id, paid=NOW, **fields):
    request = ReviewRequest(invoice_id=invoice_id, customer_id=customer.id, payment_date=paid, **fields)
    session.add(request)
    session.flush()
    return request


def add_sent(session, customer, invoice_id, sent_at, reminder=ReminderStatus.PENDING, **fields):
    """A request that was already emailed earlier."""
    return add_request(
        session,
        customer,
        invoice_id,
        email_status=EmailStatus.SENT,
        initial_email_sent_at=sent_at,
        reminder_status=reminder,
        reminder_due_at=sent_at + timedelta(days=7),
        **fields,
    )


def check(session, settings, now=NOW):
    result = process_pending(session, settings, now=now)
    session.commit()
    return result


def log_entries(session, event="request_skipped"):
    return list(session.scalars(select(ActivityLog).where(ActivityLog.event == event)))


# --- a normal customer ----------------------------------------------------------


def test_customer_with_no_history_is_eligible(session, settings):
    request = add_request(session, add_customer(session), "INV-1")
    result = check(session, settings)
    assert result.eligible_ids == [request.id] and result.skipped == 0
    assert request.email_status is EmailStatus.PENDING  # stays pending until it is sent
    assert request.skip_reason is None
    assert log_entries(session) == []


def test_two_unrelated_customers_are_both_eligible(session, settings):
    a = add_request(session, add_customer(session, "C1", email="a@example.com"), "INV-1")
    b = add_request(session, add_customer(session, "C2", email="b@example.com"), "INV-2")
    assert sorted(check(session, settings).eligible_ids) == sorted([a.id, b.id])


# --- rule 1: a usable email ----------------------------------------------------------


@pytest.mark.parametrize(
    "email, reason_part",
    [(None, "No email"), ("", "No email"), ("   ", "No email"), ("not-an-email", "Invalid email"), ("a@b", "Invalid email")],
)
def test_missing_or_invalid_email_is_skipped_with_a_reason(session, settings, email, reason_part):
    request = add_request(session, add_customer(session, email=email), "INV-1")
    result = check(session, settings)
    assert (result.skipped, result.eligible_ids) == (1, [])
    assert request.email_status is EmailStatus.SKIPPED
    assert reason_part in request.skip_reason
    [entry] = log_entries(session)
    assert entry.level == "warning"  # someone may want to fix the address
    assert entry.invoice_id == "INV-1" and reason_part in entry.message


def test_skip_reason_always_fits_its_column(session, settings):
    # 320 is the most the email column holds; Postgres refuses anything longer.
    request = add_request(session, add_customer(session, email="x" * 320), "INV-1")
    check(session, settings)
    assert len(request.skip_reason) <= 200


# --- rule 2: the six-month waiting period -------------------------------------------------


def test_recent_request_blocks_a_new_one(session, settings):
    customer = add_customer(session)
    add_sent(session, customer, "INV-OLD", sent_at=at(2026, 9, 21))  # three months ago
    new = add_request(session, customer, "INV-NEW")
    result = check(session, settings)
    assert result.eligible_ids == [] and new.email_status is EmailStatus.SKIPPED
    assert "request was sent on 2026-09-21" in new.skip_reason
    assert "next request allowed from 2027-03-21" in new.skip_reason
    assert log_entries(session)[0].level == "info"  # an expected outcome, not a problem


def test_customer_becomes_eligible_again_after_six_months(session, settings):
    customer = add_customer(session)
    add_sent(session, customer, "INV-OLD", sent_at=at(2026, 5, 20))  # seven months ago
    new = add_request(session, customer, "INV-NEW")
    assert check(session, settings).eligible_ids == [new.id]


def test_boundary_is_exactly_six_calendar_months(session, settings):
    customer = add_customer(session)
    add_sent(session, customer, "INV-OLD", sent_at=at(2026, 6, 21))
    on_the_day = add_request(session, customer, "INV-NEW")
    assert check(session, settings, now=at(2026, 12, 21)).eligible_ids == [on_the_day.id]

    other = add_customer(session, "C2", email="b@example.com")
    add_sent(session, other, "INV-OLD2", sent_at=at(2026, 6, 22))
    day_before = add_request(session, other, "INV-NEW2")
    result = check(session, settings, now=at(2026, 12, 21))
    assert day_before.id not in result.eligible_ids  # one day short of six months
    assert day_before.email_status is EmailStatus.SKIPPED


def test_stored_next_eligible_date_is_respected(session, settings):
    blocked = add_request(session, add_customer(session, next_eligible_at=at(2027, 2, 1)), "INV-1")
    allowed = add_request(
        session, add_customer(session, "C2", email="b@example.com", next_eligible_at=at(2026, 12, 1)), "INV-2"
    )
    result = check(session, settings)
    assert result.eligible_ids == [allowed.id]
    assert blocked.email_status is EmailStatus.SKIPPED and "2027-02-01" in blocked.skip_reason


def test_a_received_review_blocks_for_six_months_from_the_review(session, settings):
    customer = add_customer(session)
    add_sent(
        session,
        customer,
        "INV-OLD",
        sent_at=at(2026, 9, 1),
        reminder=ReminderStatus.CANCELLED,
        review_status=ReviewStatus.RECEIVED,
        review_received_at=at(2026, 11, 15),
    )
    new = add_request(session, customer, "INV-NEW")
    check(session, settings)
    assert "review was received on 2026-11-15" in new.skip_reason
    assert "next request allowed from 2027-05-15" in new.skip_reason  # six months after the review, not the email


def test_the_longest_waiting_period_wins(session, settings):
    customer = add_customer(session, next_eligible_at=at(2027, 1, 10))
    add_sent(session, customer, "INV-OLD", sent_at=at(2026, 12, 1))  # until 2027-06-01
    new = add_request(session, customer, "INV-NEW")
    check(session, settings)
    assert "2027-06-01" in new.skip_reason


def test_setting_controls_the_length_of_the_wait(session, settings):
    customer = add_customer(session)
    add_sent(session, customer, "INV-OLD", sent_at=at(2026, 8, 21))  # four months ago
    short = add_request(session, customer, "INV-1")
    assert check(session, settings.model_copy(update={"suppression_months": 3})).eligible_ids == [short.id]

    other = add_customer(session, "C2", email="b@example.com")
    add_sent(session, other, "INV-OLD2", sent_at=at(2026, 4, 21))  # eight months ago
    long = add_request(session, other, "INV-2")
    assert check(session, settings.model_copy(update={"suppression_months": 12})).eligible_ids == []
    assert long.email_status is EmailStatus.SKIPPED


def test_demo_clock_jump_ends_the_waiting_period(session, settings):
    customer = add_customer(session)
    add_sent(session, customer, "INV-OLD", sent_at=clock.now())

    clock.advance(timedelta(days=170))  # about five and a half months
    early = add_request(session, customer, "INV-1", paid=clock.now())
    process_pending(session, settings)
    assert early.email_status is EmailStatus.SKIPPED

    clock.advance(timedelta(days=30))  # now past six months
    late = add_request(session, customer, "INV-2", paid=clock.now())
    assert process_pending(session, settings).eligible_ids == [late.id]


def test_a_stuck_old_reminder_does_not_block_a_customer_forever(session, settings):
    customer = add_customer(session)
    # Sent a year ago, reminder never got marked as done.
    add_sent(session, customer, "INV-STUCK", sent_at=at(2025, 12, 1), reminder=ReminderStatus.PENDING)
    new = add_request(session, customer, "INV-NEW")
    assert check(session, settings).eligible_ids == [new.id]


def test_requests_that_never_went_out_do_not_block(session, settings):
    customer = add_customer(session)
    add_request(session, customer, "INV-1", email_status=EmailStatus.SKIPPED, skip_reason="No email")
    add_request(session, customer, "INV-2", email_status=EmailStatus.FAILED, last_error="SMTP down")
    new = add_request(session, customer, "INV-3")
    assert check(session, settings).eligible_ids == [new.id]


# --- same person under two QuickBooks customers ------------------------------------------


def test_waiting_period_follows_the_email_address(session, settings):
    first = add_customer(session, "C1", email="ali@example.com")
    add_sent(session, first, "INV-OLD", sent_at=at(2026, 11, 1))
    second = add_customer(session, "C2", name="Ali K.", email="  ALI@Example.com ")
    new = add_request(session, second, "INV-NEW")
    check(session, settings)
    assert new.email_status is EmailStatus.SKIPPED and "sent on 2026-11-01" in new.skip_reason


def test_different_emails_do_not_affect_each_other(session, settings):
    add_sent(session, add_customer(session, "C1", email="ali@example.com"), "INV-OLD", sent_at=at(2026, 11, 1))
    other = add_request(session, add_customer(session, "C2", email="sara@example.com"), "INV-NEW")
    assert check(session, settings).eligible_ids == [other.id]


# --- rule 3: an active request ------------------------------------------------------------


def test_active_request_blocks_a_new_one(session, settings):
    """Normally the waiting period already covers this; it is the safety net if the
    waiting period is set very short."""
    no_wait = settings.model_copy(update={"suppression_months": 0})
    customer = add_customer(session)
    add_sent(session, customer, "INV-ACTIVE", sent_at=at(2026, 12, 20))
    new = add_request(session, customer, "INV-NEW")
    check(session, settings=no_wait)
    assert new.email_status is EmailStatus.SKIPPED
    assert "invoice INV-ACTIVE is still active" in new.skip_reason


@pytest.mark.parametrize(
    "fields",
    [
        {"reminder": ReminderStatus.SENT},  # the request has run its course
        {"reminder": ReminderStatus.CANCELLED},
        {"reminder": ReminderStatus.PENDING, "review_status": ReviewStatus.RECEIVED, "review_received_at": at(2026, 12, 1)},
    ],
)
def test_finished_requests_are_not_active(session, settings, fields):
    no_wait = settings.model_copy(update={"suppression_months": 0})
    customer = add_customer(session)
    add_sent(session, customer, "INV-DONE", sent_at=at(2026, 12, 10), **fields)
    new = add_request(session, customer, "INV-NEW")
    assert check(session, settings=no_wait).eligible_ids == [new.id]


# --- rule 4: one request per person at a time ----------------------------------------


def test_only_the_oldest_payment_is_used_when_several_arrive_together(session, settings):
    customer = add_customer(session)
    newer = add_request(session, customer, "INV-NEWER", paid=at(2026, 12, 20))
    older = add_request(session, customer, "INV-OLDER", paid=at(2026, 12, 10))  # saved second, paid first
    result = check(session, settings)
    assert result.eligible_ids == [older.id] and result.skipped == 1
    assert newer.email_status is EmailStatus.SKIPPED
    assert "invoice INV-OLDER" in newer.skip_reason and "already being processed" in newer.skip_reason
    assert older.email_status is EmailStatus.PENDING


def test_two_customer_records_with_one_email_get_one_request(session, settings):
    a = add_request(session, add_customer(session, "C1", email="ali@example.com"), "INV-1", paid=at(2026, 12, 1))
    b = add_request(session, add_customer(session, "C2", email="ALI@example.com"), "INV-2", paid=at(2026, 12, 2))
    result = check(session, settings)
    assert result.eligible_ids == [a.id] and b.email_status is EmailStatus.SKIPPED


def test_a_blocked_customer_has_every_pending_request_skipped(session, settings):
    customer = add_customer(session, next_eligible_at=at(2027, 3, 1))
    first = add_request(session, customer, "INV-1", paid=at(2026, 12, 1))
    second = add_request(session, customer, "INV-2", paid=at(2026, 12, 2))
    result = check(session, settings)
    assert result.skipped == 2 and result.eligible_ids == []
    assert first.skip_reason == second.skip_reason and "2027-03-01" in first.skip_reason


def test_a_pending_request_left_from_before_still_wins_over_a_newcomer(session, settings):
    """If sending the first one is still being retried, a later invoice must not jump the queue."""
    customer = add_customer(session)
    waiting = add_request(session, customer, "INV-WAITING", paid=at(2026, 12, 1), email_attempts=2)
    newcomer = add_request(session, customer, "INV-NEWCOMER", paid=at(2026, 12, 20))
    assert check(session, settings).eligible_ids == [waiting.id]
    assert newcomer.email_status is EmailStatus.SKIPPED


# --- repeat runs ---------------------------------------------------------------------


def test_running_twice_does_not_log_or_skip_again(session, settings):
    customer = add_customer(session, email=None)
    add_request(session, customer, "INV-1")
    ok = add_request(session, add_customer(session, "C2", email="b@example.com"), "INV-2")
    first = check(session, settings)
    second = check(session, settings)
    assert (first.skipped, second.skipped) == (1, 0)
    assert len(log_entries(session)) == 1
    assert second.eligible_ids == [ok.id]  # still waiting to be sent, so still reported


def test_only_pending_requests_are_touched(session, settings):
    customer = add_customer(session, email=None)
    sent = add_request(session, customer, "INV-SENT", email_status=EmailStatus.SENT, initial_email_sent_at=at(2026, 12, 1))
    skipped = add_request(session, customer, "INV-SKIPPED", email_status=EmailStatus.SKIPPED, skip_reason="old reason")
    check(session, settings)
    assert sent.email_status is EmailStatus.SENT
    assert skipped.skip_reason == "old reason"


def test_a_skipped_invoice_is_not_emailed_after_the_wait_ends(session, settings):
    customer = add_customer(session)
    add_sent(session, customer, "INV-OLD", sent_at=at(2026, 12, 1))
    blocked = add_request(session, customer, "INV-BLOCKED")
    check(session, settings, now=at(2026, 12, 21))
    assert blocked.email_status is EmailStatus.SKIPPED
    check(session, settings, now=at(2027, 8, 1))  # long after the wait
    assert blocked.email_status is EmailStatus.SKIPPED


# --- through the sync -----------------------------------------------------------------


def paid_invoice(factory, name="Ali Khan", email="ali@example.com"):
    with factory() as session:
        sim = Simulator(session)
        customer = sim.create_customer(name, email)
        invoice = sim.create_invoice(customer_ref(customer.id), 10000)
        sim.pay_invoice(invoice_ref(invoice.id))
        session.commit()
        return invoice_ref(invoice.id)


def statuses(factory):
    with factory() as session:
        return {r.invoice_id: (r.email_status.value, r.skip_reason) for r in session.scalars(select(ReviewRequest))}


def test_sync_clears_a_good_customer_and_skips_one_without_email(factory, settings):
    good = paid_invoice(factory)
    bad = paid_invoice(factory, "Sara Ahmed", email=None)
    result = run_sync(settings, factory, SimulatedSource(factory))
    assert (result.new_requests, result.skipped, result.ready_to_send) == (2, 1, 1)
    assert "1 skipped, 1 ready to send" in result.message
    found = statuses(factory)
    assert found[good] == ("pending", None)
    assert found[bad][0] == "skipped" and "No email" in found[bad][1]


def test_sync_skips_a_second_invoice_for_the_same_customer(factory, settings):
    with factory() as session:
        sim = Simulator(session)
        customer = sim.create_customer("Ali Khan", "ali@example.com")
        refs = []
        for _ in range(2):
            invoice = sim.create_invoice(customer_ref(customer.id), 5000)
            sim.pay_invoice(invoice_ref(invoice.id))
            refs.append(invoice_ref(invoice.id))
        session.commit()
    result = run_sync(settings, factory, SimulatedSource(factory))
    assert (result.new_requests, result.skipped, result.ready_to_send) == (2, 1, 1)
    found = statuses(factory)
    assert found[refs[0]][0] == "pending" and found[refs[1]][0] == "skipped"


def test_later_syncs_keep_the_decisions(factory, settings):
    paid_invoice(factory)
    paid_invoice(factory, "Sara Ahmed", email="nope")
    source = SimulatedSource(factory)
    run_sync(settings, factory, source)
    again = run_sync(settings, factory, source)
    assert (again.new_requests, again.skipped, again.ready_to_send) == (0, 0, 1)
    with factory() as session:
        assert len(log_entries(session)) == 1


# --- the read-only views -------------------------------------------------------------


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings, start_background_jobs=False)) as client:
        yield client


def test_requests_endpoint_shows_status_and_skip_reason(client):
    good = client.post("/sim/customers", json={"name": "Ali Khan", "email": "ali@example.com"}).json()
    bad = client.post("/sim/customers", json={"name": "Sara Ahmed", "email": "nope"}).json()
    for customer in (good, bad):
        invoice = client.post("/sim/invoices", json={"customer_id": customer["customer_id"], "amount": "50.00"}).json()
        client.post(f"/sim/invoices/{invoice['invoice_id']}/pay")
    client.post("/sync/run")

    rows = {r["customer_name"]: r for r in client.get("/requests").json()}
    assert rows["Ali Khan"]["email_status"] == "pending" and rows["Ali Khan"]["skip_reason"] is None
    assert rows["Sara Ahmed"]["email_status"] == "skipped"
    assert "Invalid email" in rows["Sara Ahmed"]["skip_reason"]

    only_skipped = client.get("/requests", params={"status": "skipped"}).json()
    assert [r["customer_name"] for r in only_skipped] == ["Sara Ahmed"]
    assert client.get("/requests", params={"status": "bogus"}).status_code == 422


def test_log_endpoint_can_filter_by_level(client):
    customer = client.post("/sim/customers", json={"name": "Sara", "email": None}).json()
    invoice = client.post("/sim/invoices", json={"customer_id": customer["customer_id"], "amount": "50.00"}).json()
    client.post(f"/sim/invoices/{invoice['invoice_id']}/pay")
    client.post("/sync/run")

    warnings = client.get("/log", params={"level": "warning"}).json()
    assert len(warnings) == 1 and "No email" in warnings[0]["message"]
    assert client.get("/log", params={"level": "error"}).json() == []
    assert client.get("/log", params={"level": "loud"}).status_code == 422
