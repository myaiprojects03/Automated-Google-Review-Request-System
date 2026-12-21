"""Opt-out links: every email carries one, and using it stops all future emails."""

import hashlib
import hmac

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import clock
from app.config import Settings
from app.eligibility import same_customers
from app.events import log_event
from app.models import Customer, ReminderStatus, ReviewRequest

_PURPOSE = "unsubscribe:"


def _sign(secret: str, customer_id: int) -> str:
    return hmac.new(secret.encode(), f"{_PURPOSE}{customer_id}".encode(), hashlib.sha256).hexdigest()[:32]


def make_token(secret: str, customer_id: int) -> str:
    return f"{customer_id}.{_sign(secret, customer_id)}"


def read_token(secret: str, token: str) -> int | None:
    """The customer ID in a valid token, or None if it was forged or damaged."""
    if not secret:
        return None
    left, _, signature = token.partition(".")
    if not left.isdigit() or not signature:
        return None
    if not hmac.compare_digest(_sign(secret, int(left)), signature):
        return None
    return int(left)


def unsubscribe_url(settings: Settings, customer_id: int) -> str:
    token = make_token(settings.secret_key.get_secret_value(), customer_id)
    return f"{settings.base_url.rstrip('/')}/unsubscribe/{token}"


def apply_unsubscribe(session: Session, customer: Customer) -> int:
    """Stop all emails to this person. The caller commits.

    Covers every QuickBooks customer record with the same email address, and
    cancels reminders that have not been sent yet. Safe to repeat. Returns how
    many customer records were newly marked.
    """
    now = clock.now()
    marked = 0
    for record in same_customers(session, customer):
        if record.unsubscribed_at is None:
            record.unsubscribed_at = now
            marked += 1
        for request in session.scalars(
            select(ReviewRequest).where(
                ReviewRequest.customer_id == record.id,
                ReviewRequest.reminder_status == ReminderStatus.PENDING,
            )
        ):
            request.reminder_status = ReminderStatus.CANCELLED
            request.reminder_note = "Customer unsubscribed"
    if marked:
        log_event(
            session,
            "info",
            "unsubscribed",
            f"{customer.name} unsubscribed from review emails",
            qb_customer_id=customer.qb_customer_id,
        )
    return marked
