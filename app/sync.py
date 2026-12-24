"""Finds newly paid invoices and queues a review request for each one.

Each new invoice is recorded as a pending request, then the eligibility rules
(app/eligibility.py) decide whether the customer may be emailed.

Safe to run as often as you like: an invoice that is already known is never
added twice (invoice_id is unique), and a failed run leaves its progress marker
where it was so the next run covers the same ground again.
"""

import logging
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app import clock, state
from app.config import Settings
from app.eligibility import process_pending
from app.events import log_event, note_status
from app.joblock import job_lock
from app.models import Customer, EmailStatus, ReviewRequest
from app.sources.base import InvoiceRecord, InvoiceSource, SourceError, SourceNotReady

logger = logging.getLogger(__name__)

# Re-read a little before the saved progress marker, so a change that landed
# in the same moment as the last run is not missed. Harmless: repeats are ignored.
OVERLAP = timedelta(minutes=2)

@dataclass
class SyncResult:
    status: str = "ok"  # ok / not_ready / error / busy
    message: str = ""
    checked: int = 0
    not_fully_paid: int = 0
    before_go_live: int = 0
    already_known: int = 0
    new_requests: int = 0
    skipped: int = 0  # requests turned down by the eligibility rules this run
    ready_to_send: int = 0  # requests that passed the rules and wait to be emailed

    def as_dict(self) -> dict:
        return asdict(self)


def run_sync(
    settings: Settings, session_factory: sessionmaker[Session], source: InvoiceSource
) -> SyncResult:
    """Run one sync. Never raises; problems are logged and returned."""
    try:
        with job_lock(session_factory) as lease:
            if lease is None:
                return SyncResult(status="busy", message="Another sync or email run is already in progress")
            return _run(settings, session_factory, source)
    except Exception as exc:  # the database could not be reached to take the lock
        logger.exception("Could not start the sync")
        return SyncResult(status="error", message=f"Could not start: {exc.__class__.__name__}")


def _run(settings: Settings, session_factory: sessionmaker[Session], source: InvoiceSource) -> SyncResult:
    result = SyncResult()
    try:
        with session_factory() as session:
            watermark_key = f"{state.WATERMARK_PREFIX}{source.name}"
            saved = state.get_state(session, watermark_key)
            since = datetime.fromisoformat(saved) - OVERLAP if saved else None
            go_live = _go_live_date(session, settings)

            records = source.list_changed_invoices(since)

            for record in records:
                _process(session, record, go_live, result)

            # Apply the eligibility rules to everything still pending, including
            # requests left over from earlier runs.
            decided = process_pending(session, settings)
            result.skipped = decided.skipped
            result.ready_to_send = len(decided.eligible_ids)

            if records:
                newest = max(r.last_updated for r in records)
                if saved is None or newest > datetime.fromisoformat(saved):
                    state.set_state(session, watermark_key, newest.isoformat())

            result.message = (
                f"{result.new_requests} new paid invoice(s) queued, {result.checked} checked; "
                f"{result.skipped} skipped, {result.ready_to_send} ready to send"
            )
            state.set_state(session, state.LAST_SYNC_AT, clock.now().isoformat())
            state.set_state(session, state.LAST_SYNC_RESULT, result.message)
            if result.new_requests:
                log_event(session, "info", "sync", result.message)
            _note_status(session, "ok", "", level="info")
            session.commit()
        return result
    except SourceNotReady as exc:
        return _fail(session_factory, "not_ready", str(exc), "warning")
    except SourceError as exc:
        return _fail(session_factory, "error", str(exc), "error")
    except Exception as exc:  # a bug or a database problem: report it, do not crash the scheduler
        logger.exception("Unexpected error during sync")
        return _fail(session_factory, "error", f"Unexpected error: {exc.__class__.__name__}: {exc}", "error")


def _go_live_date(session: Session, settings: Settings) -> date:
    """Payments before this date are never emailed. Empty setting = first start."""
    if settings.go_live_date:
        return settings.go_live_date
    saved = state.get_state(session, state.GO_LIVE_DATE)
    if saved:
        return date.fromisoformat(saved)
    # "First start" is a real-world moment, so use real time. The demo clock may
    # already be jumped ahead, and resetting it later must not land before go-live.
    today = datetime.now(timezone.utc).date()
    state.set_state(session, state.GO_LIVE_DATE, today.isoformat())
    return today


def _process(session: Session, record: InvoiceRecord, go_live: date, result: SyncResult) -> None:
    result.checked += 1
    if not record.fully_paid:
        result.not_fully_paid += 1
        return
    if record.paid_at.date() < go_live:
        result.before_go_live += 1
        return
    if session.scalar(select(ReviewRequest.id).where(ReviewRequest.invoice_id == record.invoice_id)):
        result.already_known += 1
        return

    try:
        with session.begin_nested():  # if another run added it meanwhile, only this step is undone
            customer = _upsert_customer(session, record)
            session.add(
                ReviewRequest(
                    invoice_id=record.invoice_id,
                    customer_id=customer.id,
                    payment_date=record.paid_at,
                    email_status=EmailStatus.PENDING,
                )
            )
            session.flush()
    except IntegrityError:
        result.already_known += 1
        return

    result.new_requests += 1
    log_event(
        session,
        "info",
        "invoice_paid",
        f"Invoice {record.invoice_id} fully paid; review request queued for {record.customer_name}",
        invoice_id=record.invoice_id,
        qb_customer_id=record.customer_id,
    )


def _upsert_customer(session: Session, record: InvoiceRecord) -> Customer:
    # Cut to the column sizes: Postgres refuses longer values. An address this
    # long is not a real one and is skipped as invalid either way.
    name = record.customer_name[:200]
    email = record.customer_email[:320] if record.customer_email else record.customer_email
    customer = session.scalar(select(Customer).where(Customer.qb_customer_id == record.customer_id))
    if customer is None:
        customer = Customer(
            qb_customer_id=record.customer_id,
            name=name,
            email=email,
        )
        session.add(customer)
    else:  # keep name and email current with QuickBooks
        customer.name = name
        customer.email = email
    session.flush()
    return customer


def _note_status(session: Session, status: str, message: str, level: str) -> None:
    note_status(session, state.SYNC_STATUS, "sync", status, message, level)


def _fail(session_factory: sessionmaker[Session], status: str, message: str, level: str) -> SyncResult:
    try:
        with session_factory() as session:
            _note_status(session, status, message, level)
            session.commit()
    except Exception:
        logger.exception("Could not record the sync problem")
    return SyncResult(status=status, message=message)
