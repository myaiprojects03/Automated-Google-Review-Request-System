"""Decides which queued review requests may actually be emailed.

Rules, applied in this order to every request that is still "pending":

1. The customer needs a valid email address, and must not have unsubscribed.
2. The customer must not have been asked, or have left a review, within the
   last SUPPRESSION_MONTHS months (six by default).
3. The customer must not have another request that is still active (sent,
   with its reminder still to come).
4. Only one request per customer goes out at a time: if several unpaid-then-paid
   invoices arrive together, the oldest is used and the rest are skipped.

A request that fails a rule becomes "skipped" with the reason saved on it and
written to the activity log. A request that passes stays "pending" and is
returned to the caller, which sends it (Phase 4). A skipped request is final:
an invoice paid during a waiting period is not emailed later, once the period
ends.

"Same customer" means the same QuickBooks customer ID or the same email
address, because one person can exist twice in QuickBooks.
"""

import threading
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app import clock
from app.config import Settings
from app.emailcheck import check_email
from app.events import log_event
from app.models import Customer, EmailStatus, ReminderStatus, ReviewRequest, ReviewStatus
from app.timeutil import add_months

_process_lock = threading.Lock()


@dataclass(frozen=True)
class Decision:
    eligible: bool
    code: str  # ok / no_email / invalid_email / cooldown / active_request / duplicate
    reason: str = ""


@dataclass
class ProcessResult:
    skipped: int = 0
    eligible_ids: list[int] = field(default_factory=list)  # requests cleared to be sent


def _day(value: datetime) -> str:
    return value.date().isoformat()


def same_customers(session: Session, customer: Customer) -> list[Customer]:
    """The customer plus any other QuickBooks customer with the same email."""
    conditions = [Customer.id == customer.id]
    normalized = check_email(customer.email).normalized
    if normalized:
        conditions.append(func.lower(func.trim(Customer.email)) == normalized)
    return list(session.scalars(select(Customer).where(or_(*conditions))))


def evaluate(session: Session, request: ReviewRequest, settings: Settings, now: datetime) -> Decision:
    """Apply rules 1 to 3 to one request."""
    customer = request.customer

    email = check_email(customer.email)
    if not email.valid:
        return Decision(False, email.code, email.reason)

    same = same_customers(session, customer)
    if any(c.unsubscribed_at for c in same):
        return Decision(False, "unsubscribed", "Customer has unsubscribed from review emails")

    others = list(
        session.scalars(
            select(ReviewRequest).where(
                ReviewRequest.customer_id.in_([c.id for c in same]),
                ReviewRequest.id != request.id,
            )
        )
    )
    months = settings.suppression_months

    # Rule 2: waiting period. Gather every reason the customer might be blocked,
    # then use the one that lasts longest.
    blocks: list[tuple[datetime, str]] = []
    for c in same:
        if c.next_eligible_at:
            blocks.append((c.next_eligible_at, "Customer is in a waiting period"))
    for other in others:
        if other.email_status is EmailStatus.SENT and other.initial_email_sent_at:
            blocks.append(
                (
                    add_months(other.initial_email_sent_at, months),
                    f"A review request was sent on {_day(other.initial_email_sent_at)}",
                )
            )
        if other.review_status is ReviewStatus.RECEIVED and other.review_received_at:
            blocks.append(
                (
                    add_months(other.review_received_at, months),
                    f"A review was received on {_day(other.review_received_at)}",
                )
            )
    current = [block for block in blocks if block[0] > now]
    if current:
        until, why = max(current, key=lambda block: block[0])
        return Decision(False, "cooldown", f"{why}; next request allowed from {_day(until)}")

    # Rule 3: another request is still running, meaning its reminder is still
    # to come. A reminder whose date has passed does not count: otherwise one
    # stuck reminder could block a customer forever.
    for other in others:
        if (
            other.email_status is EmailStatus.SENT
            and other.reminder_status is ReminderStatus.PENDING
            and other.review_status is ReviewStatus.PENDING
            and other.reminder_due_at is not None
            and now <= other.reminder_due_at
        ):
            return Decision(
                False,
                "active_request",
                f"A review request for invoice {other.invoice_id} is still active",
            )

    return Decision(True, "ok")


def process_pending(session: Session, settings: Settings, now: datetime | None = None) -> ProcessResult:
    """Check every pending request. Skipped ones are saved; the caller commits.

    Only one check runs at a time (the sync and the email run both call this),
    so two callers can never decide on the same request at once.
    """
    with _process_lock:
        return _process_pending(session, settings, now)


def _process_pending(session: Session, settings: Settings, now: datetime | None) -> ProcessResult:
    now = now or clock.now()
    result = ProcessResult()

    pending = list(
        session.scalars(
            select(ReviewRequest)
            .where(ReviewRequest.email_status == EmailStatus.PENDING)
            .order_by(ReviewRequest.payment_date, ReviewRequest.id)  # oldest payment first
        )
    )

    # Rule 4: group by person, so one customer never gets two emails at once.
    groups: dict[tuple, list[ReviewRequest]] = {}
    for request in pending:
        email = check_email(request.customer.email)
        key = ("email", email.normalized) if email.valid else ("customer", request.customer_id)
        groups.setdefault(key, []).append(request)

    for requests in groups.values():
        first, rest = requests[0], requests[1:]
        decision = evaluate(session, first, settings, now)
        if decision.eligible:
            result.eligible_ids.append(first.id)
            for duplicate in rest:
                _skip(
                    session,
                    duplicate,
                    Decision(
                        False,
                        "duplicate",
                        f"Another invoice for this customer (invoice {first.invoice_id}) is already being processed",
                    ),
                )
                result.skipped += 1
        else:
            for request in requests:
                _skip(session, request, decision)
                result.skipped += 1

    return result


def _skip(session: Session, request: ReviewRequest, decision: Decision) -> None:
    request.email_status = EmailStatus.SKIPPED
    request.skip_reason = decision.reason[:200]
    needs_attention = decision.code in ("no_email", "invalid_email")
    log_event(
        session,
        "warning" if needs_attention else "info",
        "request_skipped",
        f"Invoice {request.invoice_id} skipped: {decision.reason}",
        invoice_id=request.invoice_id,
        qb_customer_id=request.customer.qb_customer_id,
    )
