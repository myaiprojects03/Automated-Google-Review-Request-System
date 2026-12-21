"""Read-only views of the review requests and the activity log.

The dashboard in Phase 5 will show the same information.
"""

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session, joinedload

from app.db import get_session
from app.models import ActivityLog, EmailStatus, ReviewRequest

router = APIRouter(tags=["Requests"])


def _iso(value):
    return value.isoformat() if value else None


@router.get("/requests")
def list_requests(
    status: EmailStatus | None = Query(default=None, description="Filter by email status"),
    limit: int = Query(default=100, ge=1, le=500),
    session: Session = Depends(get_session),
):
    """Every review request, newest first, with its status and any skip reason."""
    query = select(ReviewRequest).options(joinedload(ReviewRequest.customer))
    if status:
        query = query.where(ReviewRequest.email_status == status)
    rows = session.scalars(query.order_by(ReviewRequest.id.desc()).limit(limit)).all()
    return [
        {
            "id": r.id,
            "invoice_id": r.invoice_id,
            "customer_id": r.customer.qb_customer_id,
            "customer_name": r.customer.name,
            "email": r.customer.email,
            "payment_date": _iso(r.payment_date),
            "email_status": r.email_status.value,
            "skip_reason": r.skip_reason,
            "initial_email_sent_at": _iso(r.initial_email_sent_at),
            "reminder_status": r.reminder_status.value if r.reminder_status else None,
            "reminder_due_at": _iso(r.reminder_due_at),
            "review_status": r.review_status.value,
            "review_received_at": _iso(r.review_received_at),
            "next_eligible_at": _iso(r.customer.next_eligible_at),
        }
        for r in rows
    ]


@router.get("/log")
def activity_log(
    level: str | None = Query(default=None, pattern="^(info|warning|error)$"),
    limit: int = Query(default=100, ge=1, le=500),
    session: Session = Depends(get_session),
):
    """Recent activity, newest first. Use level=error to see only problems."""
    query = select(ActivityLog)
    if level:
        query = query.where(ActivityLog.level == level)
    rows = session.scalars(query.order_by(ActivityLog.id.desc()).limit(limit)).all()
    return [
        {
            "time": _iso(r.created_at),
            "level": r.level,
            "event": r.event,
            "message": r.message,
            "invoice_id": r.invoice_id,
            "customer_id": r.qb_customer_id,
        }
        for r in rows
    ]
