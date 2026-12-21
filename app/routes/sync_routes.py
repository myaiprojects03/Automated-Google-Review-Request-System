"""Run a sync by hand and see how the last one went."""

from fastapi import APIRouter, Depends, Request
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import state
from app.db import get_session
from app.models import ReviewRequest
from app.sync import run_sync

router = APIRouter(prefix="/sync", tags=["Sync"])


@router.post("/run")
def run_now(request: Request):
    """Check for paid invoices right now instead of waiting for the timer."""
    app = request.app
    return run_sync(app.state.settings, app.state.session_factory, app.state.source).as_dict()


@router.get("/status")
def sync_status(request: Request, session: Session = Depends(get_session)):
    counts = dict(
        session.execute(
            select(ReviewRequest.email_status, func.count()).group_by(ReviewRequest.email_status)
        ).all()
    )
    return {
        "source": request.app.state.source.name,
        "last_sync_at": state.get_state(session, state.LAST_SYNC_AT),
        "last_sync_result": state.get_state(session, state.LAST_SYNC_RESULT),
        "status": state.get_state(session, state.SYNC_STATUS),
        "go_live_date": state.get_state(session, state.GO_LIVE_DATE)
        or (request.app.state.settings.go_live_date.isoformat() if request.app.state.settings.go_live_date else None),
        "review_requests": {status.value: n for status, n in counts.items()},
    }
