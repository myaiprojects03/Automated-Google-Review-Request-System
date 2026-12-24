"""The sync, tested against the simulated QuickBooks."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app import clock, state
from app.models import ActivityLog, Customer, EmailStatus, ReviewRequest
from app.sources.base import InvoiceRecord, SourceError, SourceNotReady
from app.sources.simulated import SimulatedSource, Simulator, customer_ref, invoice_ref
from app.joblock import job_lock
from app.sync import run_sync


@pytest.fixture
def factory(engine):
    return sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def source(factory):
    return SimulatedSource(factory)


def new_invoice(factory, name="Ali Khan", email="ali@example.com", amount=15000, pay="full"):
    """Create a customer and invoice in the simulator. pay: 'full', 'none' or cents."""
    with factory() as session:
        sim = Simulator(session)
        customer = sim.create_customer(name, email)
        invoice = sim.create_invoice(customer_ref(customer.id), amount)
        if pay == "full":
            sim.pay_invoice(invoice_ref(invoice.id))
        elif pay != "none":
            sim.pay_invoice(invoice_ref(invoice.id), pay)
        session.commit()
        return invoice_ref(invoice.id), customer_ref(customer.id)


def requests_in_db(factory):
    with factory() as session:
        return session.scalars(select(ReviewRequest).order_by(ReviewRequest.id)).all()


def events(factory, name):
    with factory() as session:
        return session.scalars(select(ActivityLog).where(ActivityLog.event == name)).all()


class FakeSource:
    name = "fake"

    def __init__(self, records=None, error=None):
        self.records = records or []
        self.error = error
        self.calls = []

    def list_changed_invoices(self, since):
        self.calls.append(since)
        if self.error:
            raise self.error
        return self.records


def record(**overrides):
    values = dict(
        invoice_id="INV-1",
        customer_id="C-1",
        customer_name="Ali Khan",
        customer_email="ali@example.com",
        total=Decimal("100"),
        balance=Decimal("0"),
        payment_dates=(datetime.now(timezone.utc),),
        last_updated=datetime.now(timezone.utc),
    )
    values.update(overrides)
    return InvoiceRecord(**values)


# --- what counts as "fully paid" ---------------------------------------------


def test_fully_paid_invoice_is_detected(factory, source, settings):
    invoice_id, customer_id = new_invoice(factory)
    result = run_sync(settings, factory, source)

    assert (result.status, result.new_requests) == ("ok", 1)
    [request] = requests_in_db(factory)
    assert request.invoice_id == invoice_id
    assert request.email_status is EmailStatus.PENDING
    assert request.payment_date is not None
    with factory() as session:
        customer = session.scalar(select(Customer))
    assert (customer.qb_customer_id, customer.name, customer.email) == (
        customer_id,
        "Ali Khan",
        "ali@example.com",
    )


def test_unpaid_invoice_is_ignored(factory, source, settings):
    new_invoice(factory, pay="none")
    result = run_sync(settings, factory, source)
    assert (result.new_requests, result.not_fully_paid) == (0, 1)
    assert requests_in_db(factory) == []


def test_partially_paid_invoice_is_ignored_until_fully_paid(factory, source, settings):
    invoice_id, _ = new_invoice(factory, amount=10000, pay=4000)
    assert run_sync(settings, factory, source).new_requests == 0
    assert requests_in_db(factory) == []

    with factory() as session:
        Simulator(session).pay_invoice(invoice_id)  # pays the remaining 60.00
        session.commit()
    assert run_sync(settings, factory, source).new_requests == 1
    assert len(requests_in_db(factory)) == 1


def test_voided_invoice_is_not_treated_as_paid(factory, source, settings):
    invoice_id, _ = new_invoice(factory, pay="none")
    with factory() as session:
        Simulator(session).void_invoice(invoice_id)
        session.commit()
    result = run_sync(settings, factory, source)
    assert result.new_requests == 0
    assert requests_in_db(factory) == []


def test_zero_balance_without_a_payment_is_not_paid():
    credit_only = record(payment_dates=())  # balance 0 but no payment: cleared by a credit
    assert credit_only.fully_paid is False
    assert record(total=Decimal("0")).fully_paid is False
    assert record().fully_paid is True


# --- duplicates ---------------------------------------------------------------


def test_running_the_sync_twice_does_not_duplicate(factory, source, settings):
    new_invoice(factory)
    assert run_sync(settings, factory, source).new_requests == 1
    second = run_sync(settings, factory, source)
    assert second.new_requests == 0
    assert len(requests_in_db(factory)) == 1


def test_repeated_payment_event_does_not_duplicate(factory, source, settings):
    invoice_id, _ = new_invoice(factory)
    run_sync(settings, factory, source)
    with factory() as session:
        Simulator(session).touch_invoice(invoice_id)  # the same event arrives again
        session.commit()
    result = run_sync(settings, factory, source)
    assert (result.new_requests, result.already_known) == (0, 1)
    assert len(requests_in_db(factory)) == 1


def test_database_blocks_a_duplicate_even_if_the_check_is_skipped(factory, settings):
    """Two syncs racing each other: the unique invoice ID is the last line of defence."""
    fake = FakeSource([record()])
    run_sync(settings, factory, fake)
    with factory() as session:
        customer = session.scalar(select(Customer))
        session.add(ReviewRequest(invoice_id="INV-1", customer_id=customer.id))
        with pytest.raises(Exception):
            session.commit()


def test_two_invoices_for_one_customer_share_the_customer_row(factory, settings):
    fake = FakeSource([record(invoice_id="INV-1"), record(invoice_id="INV-2")])
    result = run_sync(settings, factory, fake)
    assert result.new_requests == 2
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Customer)) == 1


def test_customer_details_are_refreshed(factory, settings):
    run_sync(settings, factory, FakeSource([record(invoice_id="INV-1")]))
    run_sync(
        settings,
        factory,
        FakeSource([record(invoice_id="INV-2", customer_name="Ali K.", customer_email=None)]),
    )
    with factory() as session:
        customer = session.scalar(select(Customer))
    assert (customer.name, customer.email) == ("Ali K.", None)


def test_customer_without_email_is_still_recorded(factory, source, settings):
    """Skipping bad emails is decided in Phase 3; here it must just not break."""
    new_invoice(factory, email=None)
    assert run_sync(settings, factory, source).new_requests == 1
    with factory() as session:
        assert session.scalar(select(Customer)).email is None


# --- go-live date -------------------------------------------------------------


def test_payments_before_the_go_live_date_are_ignored(factory, source, settings):
    new_invoice(factory)
    tomorrow = clock.now().date() + timedelta(days=1)
    result = run_sync(settings.model_copy(update={"go_live_date": tomorrow}), factory, source)
    assert (result.new_requests, result.before_go_live) == (0, 1)
    assert requests_in_db(factory) == []


def test_payments_on_the_go_live_date_count(factory, source, settings):
    new_invoice(factory)
    today = clock.now().date()
    result = run_sync(settings.model_copy(update={"go_live_date": today}), factory, source)
    assert result.new_requests == 1


def test_empty_go_live_date_is_fixed_at_the_first_sync(factory, source, settings):
    run_sync(settings, factory, source)
    with factory() as session:
        saved = state.get_state(session, state.GO_LIVE_DATE)
    assert saved == datetime.now(timezone.utc).date().isoformat()

    # A payment made today still counts, and moving the clock does not move go-live.
    new_invoice(factory)
    assert run_sync(settings, factory, source).new_requests == 1
    clock.advance(timedelta(days=30))
    with factory() as session:
        assert state.get_state(session, state.GO_LIVE_DATE) == saved


# --- progress marker ----------------------------------------------------------


def test_later_runs_only_ask_for_recent_changes(factory, settings):
    fake = FakeSource([record(last_updated=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc))])
    run_sync(settings, factory, fake)
    run_sync(settings, factory, fake)
    assert fake.calls[0] is None
    # Asks from just before the newest change it saw (a small safety overlap).
    assert datetime(2026, 12, 1, 9, 55, tzinfo=timezone.utc) < fake.calls[1] < datetime(
        2026, 12, 1, 10, 0, tzinfo=timezone.utc
    )


def test_failed_run_does_not_move_the_progress_marker(factory, settings):
    ok = FakeSource([record(last_updated=datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc))])
    run_sync(settings, factory, ok)
    with factory() as session:
        before = state.get_state(session, f"{state.WATERMARK_PREFIX}fake")

    run_sync(settings, factory, FakeSource(error=SourceError("boom")))
    with factory() as session:
        assert state.get_state(session, f"{state.WATERMARK_PREFIX}fake") == before


def test_new_changes_are_found_after_the_first_sync(factory, source, settings):
    new_invoice(factory)
    run_sync(settings, factory, source)
    new_invoice(factory, name="Sara Ahmed", email="sara@example.com")
    result = run_sync(settings, factory, source)
    assert result.new_requests == 1
    assert len(requests_in_db(factory)) == 2


# --- problems are logged, retried and never crash ----------------------------


def test_source_error_is_logged_once_and_reported(factory, settings):
    fake = FakeSource(error=SourceError("QuickBooks was busy"))
    results = [run_sync(settings, factory, fake) for _ in range(3)]
    assert all(r.status == "error" for r in results)
    assert len(events(factory, "sync_error")) == 1  # not one log line per retry


def test_sync_recovers_and_says_so(factory, settings):
    run_sync(settings, factory, FakeSource(error=SourceError("down")))
    result = run_sync(settings, factory, FakeSource([record()]))
    assert (result.status, result.new_requests) == ("ok", 1)
    assert len(events(factory, "sync_recovered")) == 1


def test_not_connected_is_a_warning_not_an_error(factory, settings):
    result = run_sync(settings, factory, FakeSource(error=SourceNotReady("not connected")))
    assert result.status == "not_ready"
    [entry] = events(factory, "sync_not_ready")
    assert entry.level == "warning"


def test_unexpected_crash_is_caught_and_logged(factory, settings):
    result = run_sync(settings, factory, FakeSource(error=RuntimeError("oops")))
    assert result.status == "error"
    [entry] = events(factory, "sync_error")
    assert "oops" in entry.message


def test_a_second_sync_at_the_same_time_is_turned_away(factory, source, settings):
    with job_lock(factory) as held:  # another run, perhaps on another copy of the app
        assert held
        assert run_sync(settings, factory, source).status == "busy"
    assert run_sync(settings, factory, source).status == "ok"  # released afterwards


def test_paid_invoice_is_written_to_the_activity_log(factory, source, settings):
    invoice_id, _ = new_invoice(factory)
    run_sync(settings, factory, source)
    [entry] = events(factory, "invoice_paid")
    assert entry.invoice_id == invoice_id


# --- demo clock ---------------------------------------------------------------


def test_clock_offset_survives_a_restart(factory):
    clock.advance(timedelta(days=7))
    with factory() as session:
        state.save_clock_offset(session)
        session.commit()
    clock.reset()
    assert clock.get_offset() == timedelta(0)
    with factory() as session:
        state.load_clock_offset(session)
    assert clock.get_offset() == timedelta(days=7)


def test_clock_cannot_move_backwards():
    with pytest.raises(ValueError):
        clock.advance(timedelta(days=-1))


def test_payments_after_a_clock_jump_use_simulated_time(factory):
    clock.advance(timedelta(days=200))
    new_invoice(factory)
    source = SimulatedSource(factory)
    [rec] = source.list_changed_invoices(None)
    assert rec.paid_at.date() == (datetime.now(timezone.utc) + timedelta(days=200)).date()


def test_resetting_the_clock_forgets_sync_progress(factory, source, settings):
    new_invoice(factory)
    run_sync(settings, factory, source)
    with factory() as session:
        state.clear_watermarks(session)
        session.commit()
        assert state.get_state(session, f"{state.WATERMARK_PREFIX}simulated") is None
