"""Calendar-month arithmetic (the standard library has none)."""

import calendar
from datetime import datetime


def add_months(value: datetime, months: int) -> datetime:
    """Add whole calendar months, keeping the day where possible.

    If the target month is shorter, the day is moved to its last day, for
    example 31 August + 6 months = 28 February (29 in a leap year).
    """
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return value.replace(year=year, month=month, day=day)
