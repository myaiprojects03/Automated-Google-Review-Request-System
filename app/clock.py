"""The single source of "now" for the whole app.

Everything that needs the current time must call now() instead of
datetime.now(). The demo can move this clock forward (for example 7 days or
6 months) to see reminders and cooldowns happen without waiting.

Only app rules use this clock. Real-world timings, such as QuickBooks token
expiry, must use the real time.
"""

from datetime import datetime, timedelta, timezone

_offset = timedelta(0)


def now() -> datetime:
    return datetime.now(timezone.utc) + _offset


def get_offset() -> timedelta:
    return _offset


def set_offset(offset: timedelta) -> None:
    global _offset
    _offset = offset


def advance(delta: timedelta) -> None:
    if delta < timedelta(0):
        raise ValueError("The clock can only move forward")
    set_offset(_offset + delta)


def reset() -> None:
    set_offset(timedelta(0))
