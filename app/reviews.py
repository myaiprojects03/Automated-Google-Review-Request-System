"""Admin actions on a review request: mark the review as received, retry a failed email.

Marking a review as received:
- stores the date the review arrived (today unless the admin picks another day),
- cancels the reminder if it has not been sent yet,
- blocks new requests to that person for SUPPRESSION_MONTHS from that date.
"""

from datetime import date, datetime, time, timezone

from sqlalchemy.orm import Session

from app import clock
from app.config import Settings
from app.eligibility import same_customers
from app.events import log_event
from app.models import EmailStatus, ReminderStatus, ReviewRequest, ReviewStatus
from app.timeutil import add_months


class ActionError(Exception):
    """The action was refused; the message is meant to be shown to the admin."""


def _received_moment(received_on: date | None, request: ReviewRequest) -> datetime:
    now = clock.now()
    today = now.date()
    day = received_on or today
    if day > today:
        raise ActionError("The review date cannot be in the future.")
    if request.payment_date and day < request.payment_date.astimezone(timezone.utc).date():
        raise ActionError("The review date cannot be before the invoice was paid.")
    if day == today:
        return now
    return datetime.combine(day, time(12, 0), tzinfo=timezone.utc)


def mark_review_received(
    session: Session, request: ReviewRequest, settings: Settings, received_on: date | None = None
) -> bool:
    """Record the review. Returns False if it was already recorded (nothing changes).

    The caller commits. Raises ActionError if the request cannot take this action.
    """
    if request.review_status is ReviewStatus.RECEIVED:
        return False
    if request.email_status is not EmailStatus.SENT:
        raise ActionError("A review can only be marked as received for a request that was emailed.")

    received_at = _received_moment(received_on, request)
    request.review_status = ReviewStatus.RECEIVED
    request.review_received_at = received_at

    if request.reminder_status is ReminderStatus.PENDING:
        request.reminder_status = ReminderStatus.CANCELLED
        request.reminder_note = "Review received"

    waiting_until = add_months(received_at, settings.suppression_months)
    for customer in same_customers(session, request.customer):
        if customer.next_eligible_at is None or customer.next_eligible_at < waiting_until:
            customer.next_eligible_at = waiting_until

    log_event(
        session,
        "info",
        "review_received",
        f"Review marked as received for invoice {request.invoice_id} ({request.customer.name}); "
        f"no new request until {waiting_until.date().isoformat()}",
        invoice_id=request.invoice_id,
        qb_customer_id=request.customer.qb_customer_id,
    )
    return True


def retry_failed_email(session: Session, request: ReviewRequest) -> None:
    """Put a failed first email back in the queue. The caller commits.

    The eligibility rules are checked again before anything is sent.
    """
    if request.email_status is not EmailStatus.FAILED:
        raise ActionError("Only a request whose email failed can be retried.")
    request.email_status = EmailStatus.PENDING
    request.email_attempts = 0
    request.send_started_at = None
    log_event(
        session,
        "info",
        "email_retry_requested",
        f"Admin queued invoice {request.invoice_id} for another try",
        invoice_id=request.invoice_id,
        qb_customer_id=request.customer.qb_customer_id,
    )
