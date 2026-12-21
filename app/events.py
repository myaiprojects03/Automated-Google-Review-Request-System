"""Write entries to the activity log (shown on the dashboard) and the log file."""

import logging

from sqlalchemy.orm import Session

from app import state
from app.models import ActivityLog

_logger = logging.getLogger("activity")
_LEVELS = {"info": logging.INFO, "warning": logging.WARNING, "error": logging.ERROR}


def log_event(
    session: Session,
    level: str,
    event: str,
    message: str,
    *,
    qb_customer_id: str | None = None,
    invoice_id: str | None = None,
) -> ActivityLog:
    """Add a log row to the session. The caller commits.

    Note: if the caller rolls back, this row is rolled back with it. To record
    an error after a failure, call this again in a fresh session and commit.
    """
    if level not in _LEVELS:
        raise ValueError(f"level must be one of {sorted(_LEVELS)}")

    entry = ActivityLog(
        level=level,
        event=event,
        message=message,
        qb_customer_id=qb_customer_id,
        invoice_id=invoice_id,
    )
    session.add(entry)
    _logger.log(_LEVELS[level], "%s: %s", event, message)
    return entry


def note_status(
    session: Session, key: str, prefix: str, status: str, message: str, level: str
) -> None:
    """Log a background problem once, not on every run, and log when it recovers.

    `key` is where the last status is remembered; events are named
    "<prefix>_<status>" and "<prefix>_recovered".
    """
    current = f"{status}:{message}"
    previous = state.get_state(session, key)
    if previous == current:
        return
    state.set_state(session, key, current)
    if status == "ok":
        if previous is not None:
            log_event(session, "info", f"{prefix}_recovered", f"{prefix.capitalize()} is working again")
    else:
        log_event(session, level, f"{prefix}_{status}", message)
