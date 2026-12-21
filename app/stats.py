"""Numbers for the dashboard overview.

Everything is worked out for a time window ("last 30 days") and compared with
the window just before it. Times come from the app's clock, so the demo clock
moves these numbers too.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import (
    Customer,
    EmailLog,
    EmailStatus,
    ReminderStatus,
    ReviewRequest,
    ReviewStatus,
)

RANGES = {"7": ("Last 7 days", 7), "30": ("Last 30 days", 30), "90": ("Last 90 days", 90), "all": ("All time", None)}
DEFAULT_RANGE = "30"
SPARK_BUCKETS = 7
BAR_BUCKETS = 6
MAX_LINE_POINTS = 30


@dataclass(frozen=True)
class Window:
    key: str
    label: str
    start: datetime
    end: datetime
    prev_start: datetime | None  # None for "all time": nothing to compare with

    @property
    def days(self) -> float:
        return max((self.end - self.start).total_seconds() / 86400, 1 / 24)


def make_window(session: Session, key: str, now: datetime) -> Window:
    label, days = RANGES.get(key, RANGES[DEFAULT_RANGE])
    key = key if key in RANGES else DEFAULT_RANGE
    if days is None:
        first = session.scalar(select(func.min(ReviewRequest.payment_date)))
        start = min(first, now - timedelta(days=1)) if first else now - timedelta(days=30)
        return Window(key, label, start, now, None)
    start = now - timedelta(days=days)
    return Window(key, label, start, now, start - timedelta(days=days))


# --- counting ------------------------------------------------------------------------


def _times(session: Session, column, start: datetime, end: datetime, *where) -> list[datetime]:
    return list(
        session.scalars(select(column).where(column.is_not(None), column >= start, column <= end, *where))
    )


def bucket(times: list[datetime], start: datetime, end: datetime, n: int) -> list[int]:
    """Split [start, end] into n equal slices and count the times in each."""
    counts = [0] * n
    span = (end - start).total_seconds()
    if span <= 0:
        return counts
    for t in times:
        index = int((t - start).total_seconds() / span * n)
        counts[min(max(index, 0), n - 1)] += 1
    return counts


def delta(value: int, previous: int | None, *, up: str = "good") -> dict:
    """The small 'change since last period' line under a number.

    `lead` is the part shown in bold (+12.5%), `rest` the rest of the sentence.
    `up` says how to colour an increase: "good" (green), "neutral" or "bad".
    """
    if previous is None:
        return {"lead": "", "rest": "over all time", "text": "over all time", "tone": "flat"}
    diff = value - previous
    if diff == 0:
        text = "same as the previous period"
        return {"lead": "", "rest": text, "text": text, "tone": "flat"}
    sign = "+" if diff > 0 else "−"
    lead = f"{sign}{abs(diff) / previous * 100:.1f}%" if previous > 0 else f"{sign}{abs(diff)}"
    if up == "neutral":
        tone = "flat"
    else:
        tone = "good" if (diff > 0) == (up == "good") else "bad"
    return {"lead": lead, "rest": "from the previous period", "text": f"{lead} from the previous period", "tone": tone}


def _kpi(session: Session, window: Window, key: str, label: str, unit: str, column, *where, up: str = "good") -> dict:
    times = _times(session, column, window.start, window.end, *where)
    previous = (
        len(_times(session, column, window.prev_start, window.start - timedelta(microseconds=1), *where))
        if window.prev_start
        else None
    )
    return {
        "key": key,
        "label": label,
        "unit": unit,
        "value": len(times),
        "delta": delta(len(times), previous, up=up),
        "spark": bucket(times, window.start, window.end, SPARK_BUCKETS),
    }


# --- skip reasons --------------------------------------------------------------------

_REASONS = [
    ("No email address", ("no email address",)),
    ("Invalid email address", ("invalid email",)),
    ("Waiting period", ("next request allowed from",)),
    ("Unsubscribed", ("unsubscribed",)),
    ("Duplicate invoice", ("already being processed",)),
    ("Active request", ("is still active",)),
]


def categorise_skip(reason: str | None) -> str:
    text = (reason or "").lower()
    for label, needles in _REASONS:
        if any(n in text for n in needles):
            return label
    return "Other"


# --- the whole overview ----------------------------------------------------------------


def overview_stats(session: Session, range_key: str, now: datetime) -> dict:
    window = make_window(session, range_key, now)
    prev_end = window.start - timedelta(microseconds=1)

    kpis = [
        _kpi(session, window, "paid", "Paid invoices", "invoices", ReviewRequest.payment_date),
        _kpi(session, window, "sent", "Requests sent", "emails", ReviewRequest.initial_email_sent_at),
        _kpi(session, window, "reminders", "Reminders sent", "emails", ReviewRequest.reminder_sent_at),
        _kpi(session, window, "reviews", "Reviews received", "reviews", ReviewRequest.review_received_at),
        _kpi(session, window, "skipped", "Skipped", "requests", ReviewRequest.payment_date,
             ReviewRequest.email_status == EmailStatus.SKIPPED, up="neutral"),
    ]

    # Requests emailed in the window, and how many of those people left a review.
    sent_in_window = session.execute(
        select(ReviewRequest.review_status).where(
            ReviewRequest.initial_email_sent_at >= window.start, ReviewRequest.initial_email_sent_at <= window.end
        )
    ).scalars().all()
    reviewed = sum(1 for s in sent_in_window if s is ReviewStatus.RECEIVED)
    review_rate = round(100 * reviewed / len(sent_in_window)) if sent_in_window else None

    # What happened to the invoices paid in the window.
    outcome_rows = session.execute(
        select(ReviewRequest.email_status, func.count())
        .where(ReviewRequest.payment_date >= window.start, ReviewRequest.payment_date <= window.end)
        .group_by(ReviewRequest.email_status)
    ).all()
    outcomes = {status: n for status, n in outcome_rows}
    outcome_sent = outcomes.get(EmailStatus.SENT, 0)
    outcome_skipped = outcomes.get(EmailStatus.SKIPPED, 0)
    outcome_other = outcomes.get(EmailStatus.PENDING, 0) + outcomes.get(EmailStatus.FAILED, 0)

    reasons: dict[str, int] = {}
    for reason in session.scalars(
        select(ReviewRequest.skip_reason).where(
            ReviewRequest.email_status == EmailStatus.SKIPPED,
            ReviewRequest.payment_date >= window.start,
            ReviewRequest.payment_date <= window.end,
        )
    ):
        label = categorise_skip(reason)
        reasons[label] = reasons.get(label, 0) + 1
    top_reasons = sorted(reasons.items(), key=lambda item: (-item[1], item[0]))[:4]

    # Charts over time.
    sent_times = _times(session, ReviewRequest.initial_email_sent_at, window.start, window.end)
    emails_times = _times(session, EmailLog.created_at, window.start, window.end, EmailLog.status == "sent")
    line_points = max(2, min(MAX_LINE_POINTS, int(window.days)))

    def edges(n: int) -> list[str]:
        step = (window.end - window.start) / n
        return [(window.start + step * i).strftime("%d %b") for i in range(n)]

    now_ = window.end
    due_now = session.scalar(
        select(func.count()).where(
            ReviewRequest.email_status == EmailStatus.SENT,
            ReviewRequest.reminder_status == ReminderStatus.PENDING,
            ReviewRequest.reminder_due_at <= now_,
        )
    )
    by_email = dict(session.execute(select(ReviewRequest.email_status, func.count()).group_by(ReviewRequest.email_status)).all())
    reminders = dict(
        session.execute(
            select(ReviewRequest.reminder_status, func.count())
            .where(ReviewRequest.reminder_status.is_not(None))
            .group_by(ReviewRequest.reminder_status)
        ).all()
    )

    return {
        "window": window,
        "kpis": kpis,
        "review_rate": review_rate,
        "reviewed": reviewed,
        "sent_in_window": len(sent_in_window),
        "outcomes": {"sent": outcome_sent, "skipped": outcome_skipped, "other": outcome_other},
        "outcomes_total": outcome_sent + outcome_skipped + outcome_other,
        "skip_reasons": [{"label": label, "count": n} for label, n in top_reasons],
        "skipped_total": sum(reasons.values()),
        "bars": {"values": bucket(sent_times, window.start, window.end, BAR_BUCKETS), "labels": edges(BAR_BUCKETS)},
        "line": {"values": bucket(emails_times, window.start, window.end, line_points), "labels": edges(line_points)},
        "queue": {
            "waiting": by_email.get(EmailStatus.PENDING, 0),
            "failed": by_email.get(EmailStatus.FAILED, 0),
            "reminders_scheduled": reminders.get(ReminderStatus.PENDING, 0),
            "reminders_due": due_now,
            "unsubscribed": session.scalar(select(func.count()).where(Customer.unsubscribed_at.is_not(None))),
            "customers": session.scalar(select(func.count()).select_from(Customer)),
        },
        "prev_end": prev_end,
    }
