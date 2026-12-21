"""Write entries to the activity log (shown on the dashboard) and the log file."""

import logging

from sqlalchemy.orm import Session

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
