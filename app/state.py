"""Read and write the small key/value settings kept in the database."""

from datetime import timedelta

from sqlalchemy.orm import Session

from app import clock
from app.models import SyncState

CLOCK_OFFSET = "clock_offset_seconds"
GO_LIVE_DATE = "go_live_date"
SYNC_STATUS = "sync_status"
EMAIL_STATUS = "email_status"
LAST_SYNC_AT = "last_sync_at"
LAST_SYNC_RESULT = "last_sync_result"
WATERMARK_PREFIX = "sync_watermark:"


def get_state(session: Session, key: str, default: str | None = None) -> str | None:
    row = session.get(SyncState, key)
    return row.value if row else default


def set_state(session: Session, key: str, value: str) -> None:
    row = session.get(SyncState, key)
    if row is None:
        session.add(SyncState(key=key, value=value))
    else:
        row.value = value
    session.flush()


def delete_state(session: Session, key: str) -> None:
    row = session.get(SyncState, key)
    if row is not None:
        session.delete(row)
        session.flush()


def clear_watermarks(session: Session) -> None:
    """Make the next sync re-read everything (safe: duplicates are ignored)."""
    for row in session.query(SyncState).filter(SyncState.key.like(f"{WATERMARK_PREFIX}%")):
        session.delete(row)
    session.flush()


def load_clock_offset(session: Session) -> None:
    seconds = float(get_state(session, CLOCK_OFFSET, "0"))
    clock.set_offset(timedelta(seconds=seconds))


def save_clock_offset(session: Session) -> None:
    set_state(session, CLOCK_OFFSET, str(clock.get_offset().total_seconds()))
