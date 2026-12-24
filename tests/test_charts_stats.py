"""The dashboard's numbers (stats) and chart shapes (charts)."""

import math
import re
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy.orm import sessionmaker

from app import charts, stats
from app.models import (
    Customer,
    EmailLog,
    EmailStatus,
    ReminderStatus,
    ReviewRequest,
    ReviewStatus,
)

NOW = datetime(2026, 12, 21, 12, 0, tzinfo=timezone.utc)


def days_ago(n):
    return NOW - timedelta(days=n)


# --- charts: axis and bars ---------------------------------------------------------------


@pytest.mark.parametrize("maximum, expected_top", [(0, 4), (1, 4), (3, 4), (4, 4), (5, 8), (9, 12), (17, 20), (80, 80), (81, 100), (330, 400)])
def test_axis_top_always_covers_the_data_with_whole_numbers(maximum, expected_top):
    step, top = charts.nice_ceiling(maximum)
    assert top == step * 4 and top >= maximum and step >= 1
    assert top == expected_top


def numbers_in(text):
    return [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", text)]


def test_bars_grow_with_their_value_and_stay_inside_the_chart():
    chart = charts.bar_chart([2, 8, 4, 0, 6, 1], list("abcdef"))
    heights = []
    for bar in chart["bars"]:
        ys = [n for i, n in enumerate(numbers_in(bar["front"])) if i % 2 == 1]
        heights.append(max(ys) - min(ys))
        for n in numbers_in(bar["front"] + " " + bar["top"] + " " + bar["side"]):
            assert not math.isnan(n) and -1 <= n <= chart["width"] + 1
    assert heights[1] > heights[2] > heights[0] > heights[3] - 0.01 or heights[3] < heights[0]
    assert sum(1 for b in chart["bars"] if b["hot"]) == 1 and chart["bars"][1]["hot"]  # the tallest


def test_the_latest_bar_wins_a_tie_and_nothing_is_highlighted_when_all_are_zero():
    assert [b["hot"] for b in charts.bar_chart([5, 2, 5], list("abc"))["bars"]] == [False, False, True]
    assert not any(b["hot"] for b in charts.bar_chart([0, 0, 0], list("abc"))["bars"])


def test_the_axis_labels_match_the_scale():
    labels = [t["label"] for t in charts.bar_chart([3, 17], ["a", "b"])["ticks"]]
    assert labels == ["0", "5", "10", "15", "20"]


@pytest.mark.parametrize("values", [[], [0], [0, 0, 0], [1], [10**6, 1]])
def test_odd_data_never_breaks_the_charts(values):
    labels = [str(i) for i in range(len(values))]
    for chart in (charts.bar_chart(values, labels), charts.step_line(values, labels)):
        assert "nan" not in str(chart).lower() and "inf" not in str(chart).lower()
    assert charts.sparkline(values)["bars"] is not None


# --- charts: step line -----------------------------------------------------------------------


def test_step_line_has_only_straight_steps():
    chart = charts.step_line([1, 4, 2, 2, 7], list("abcde"))
    assert set(re.findall(r"[A-Za-z]", chart["line"])) == {"M", "H", "V"}
    assert chart["area"].startswith("M") and chart["area"].endswith("Z")
    assert chart["empty"] is False and charts.step_line([0, 0], ["a", "b"])["empty"] is True


def test_step_line_shows_a_readable_number_of_labels():
    labels = [str(i) for i in range(30)]
    assert 4 <= len(charts.step_line(list(range(30)), labels)["labels"]) <= 8
    assert len(charts.step_line([1, 2], ["a", "b"])["labels"]) == 2


# --- charts: gauge, donut, sparkline -------------------------------------------------------------


def test_gauge_fills_ticks_up_to_the_value():
    for percent in (0, 33, 100):
        gauge = charts.gauge(percent)
        lit = sum(1 for t in gauge["ticks"] if t["on"])
        assert abs(lit - (percent // 2 + (1 if percent else 0))) <= 1
    assert charts.gauge(None)["has_value"] is False and not any(t["on"] for t in charts.gauge(None)["ticks"])
    assert charts.gauge(250)["value"] == 100 and charts.gauge(-5)["value"] == 0  # never off the dial


def test_gauge_ticks_sweep_a_half_circle_from_left_to_right():
    ticks = charts.gauge(50)["ticks"]
    first, last = ticks[0], ticks[-1]
    assert float(first["x2"]) < float(last["x2"])
    assert abs(float(first["y2"]) - float(last["y2"])) < 1  # both ends at the same height
    assert float(ticks[len(ticks) // 2]["y2"]) < float(first["y2"])  # the middle is the top


def test_donut_arcs_add_up_to_the_whole_ring():
    ring = charts.donut([("Sent", 6, "blue"), ("Skipped", 3, "dark"), ("Other", 1, "grey")])
    assert ring["total"] == 10 and [a["pct"] for a in ring["arcs"]] == [60, 30, 10]
    circumference = float(ring["circumference"])
    drawn = sum(float(a["dash"]) for a in ring["arcs"])
    assert 0 < drawn < circumference  # the gaps between arcs
    assert abs(drawn + 3 * 4 - circumference) < 0.5


def test_donut_with_nothing_or_one_slice():
    empty = charts.donut([("Sent", 0, "blue"), ("Skipped", 0, "dark")])
    assert empty["total"] == 0 and all(float(a["dash"]) == 0 for a in empty["arcs"])
    single = charts.donut([("Sent", 5, "blue"), ("Skipped", 0, "dark")])
    assert abs(float(single["arcs"][0]["dash"]) - float(single["circumference"])) < 0.1  # a full ring, no gap


def test_sparkline_highlights_the_latest_peak_and_keeps_a_minimum_height():
    spark = charts.sparkline([0, 3, 1, 3, 0, 0, 2])
    assert [b["hot"] for b in spark["bars"]].index(True) == 3
    assert all(float(b["h"]) >= 6 for b in spark["bars"])
    assert len(spark["bars"]) == 7


# --- stats: windows and deltas -----------------------------------------------------------------


def test_every_known_range_gets_a_window_and_unknown_ones_fall_back(session):
    for key, days in [("7", 7), ("30", 30), ("90", 90)]:
        window = stats.make_window(session, key, NOW)
        assert window.end - window.start == timedelta(days=days)
        assert window.start - window.prev_start == timedelta(days=days)
    for junk in ["", "1", "all ", "<script>", "-5"]:
        assert stats.make_window(session, junk, NOW).key == "30"


def test_all_time_starts_at_the_first_payment_and_has_nothing_to_compare(session):
    session.add(Customer(qb_customer_id="C1", name="A", email="a@example.com"))
    session.flush()
    session.add(ReviewRequest(invoice_id="I1", customer_id=1, payment_date=days_ago(200)))
    session.commit()
    window = stats.make_window(session, "all", NOW)
    assert window.start == days_ago(200) and window.prev_start is None
    with sessionmaker(session.get_bind())() as other:
        assert stats.make_window(other, "all", NOW).start <= NOW


@pytest.mark.parametrize(
    "value, previous, up, text, tone",
    [
        (12, 10, "good", "+20.0% from the previous period", "good"),
        (8, 10, "good", "−20.0% from the previous period", "bad"),
        (5, 0, "good", "+5 from the previous period", "good"),
        (0, 0, "good", "same as the previous period", "flat"),
        (3, 3, "good", "same as the previous period", "flat"),
        (9, 3, "neutral", "+200.0% from the previous period", "flat"),
        (2, 4, "bad", "−50.0% from the previous period", "good"),
        (4, 2, "bad", "+100.0% from the previous period", "bad"),
        (7, None, "good", "over all time", "flat"),
    ],
)
def test_the_change_line(value, previous, up, text, tone):
    result = stats.delta(value, previous, up=up)
    assert (result["text"], result["tone"]) == (text, tone)
    assert f"{result['lead']} {result['rest']}".strip() == text  # the bold part + the rest = the sentence


def test_bucketing_counts_every_event_once_and_includes_the_edges():
    start, end = days_ago(10), NOW
    times = [start, start, NOW, days_ago(5), days_ago(5) + timedelta(hours=1)]
    counts = stats.bucket(times, start, end, 5)
    assert sum(counts) == 5 and counts[0] == 2 and counts[-1] == 1
    assert stats.bucket([], start, end, 3) == [0, 0, 0]
    assert stats.bucket([NOW], NOW, NOW, 3) == [0, 0, 0]  # an empty window


@pytest.mark.parametrize(
    "reason, label",
    [
        ("No email address on file", "No email address"),
        ("Invalid email address: 'omar@'", "Invalid email address"),
        ("A review request was sent on 2026-12-21; next request allowed from 2027-06-21", "Waiting period"),
        ("A review was received on 2026-12-21; next request allowed from 2027-06-21", "Waiting period"),
        ("Customer has unsubscribed from review emails", "Unsubscribed"),
        ("Another invoice for this customer (invoice SIM-I4) is already being processed", "Duplicate invoice"),
        ("A review request for invoice SIM-I1 is still active", "Active request"),
        ("something new", "Other"), ("", "Other"), (None, "Other"),
    ],
)
def test_skip_reasons_are_grouped_by_their_wording(reason, label):
    assert stats.categorise_skip(reason) == label


# --- stats: the overview ----------------------------------------------------------------------------


def seed(session, n, name=None, **fields):
    customer = Customer(qb_customer_id=f"C{n}", name=name or f"Customer {n}", email=f"c{n}@example.com")
    session.add(customer)
    session.flush()
    request = ReviewRequest(invoice_id=f"I{n}", customer_id=customer.id, **fields)
    session.add(request)
    session.flush()
    return request


def kpi(result, key):
    return next(k for k in result["kpis"] if k["key"] == key)


def test_an_empty_database_gives_zeroes_not_errors(session):
    result = stats.overview_stats(session, "30", NOW)
    assert [k["value"] for k in result["kpis"]] == [0, 0, 0, 0, 0]
    assert result["review_rate"] is None and result["outcomes_total"] == 0 and result["skip_reasons"] == []
    assert result["bars"]["values"] == [0] * stats.BAR_BUCKETS


def test_each_number_counts_the_right_events_in_the_window(session):
    seed(session, 1, payment_date=days_ago(2), email_status=EmailStatus.SENT, initial_email_sent_at=days_ago(2),
         reminder_sent_at=days_ago(1), reminder_status=ReminderStatus.SENT)
    seed(session, 2, payment_date=days_ago(3), email_status=EmailStatus.SENT, initial_email_sent_at=days_ago(3),
         review_status=ReviewStatus.RECEIVED, review_received_at=days_ago(1))
    seed(session, 3, payment_date=days_ago(4), email_status=EmailStatus.SKIPPED, skip_reason="No email address on file")
    seed(session, 4, payment_date=days_ago(60), email_status=EmailStatus.SENT, initial_email_sent_at=days_ago(60))  # outside
    session.commit()
    result = stats.overview_stats(session, "30", NOW)
    assert (kpi(result, "paid")["value"], kpi(result, "sent")["value"], kpi(result, "reminders")["value"],
            kpi(result, "reviews")["value"], kpi(result, "skipped")["value"]) == (3, 2, 1, 1, 1)
    assert stats.overview_stats(session, "all", NOW)["kpis"][0]["value"] == 4  # all time includes it
    assert stats.overview_stats(session, "7", NOW)["kpis"][0]["value"] == 3


def test_the_previous_period_feeds_the_change_line(session):
    seed(session, 1, payment_date=days_ago(2))
    seed(session, 2, payment_date=days_ago(40))
    seed(session, 3, payment_date=days_ago(45))
    session.commit()
    paid = kpi(stats.overview_stats(session, "30", NOW), "paid")
    assert paid["value"] == 1 and (paid["delta"]["text"], paid["delta"]["tone"]) == ("−50.0% from the previous period", "bad")


def test_the_review_rate_is_the_share_of_emailed_people_who_reviewed(session):
    for n in range(1, 5):
        seed(session, n, payment_date=days_ago(5), email_status=EmailStatus.SENT, initial_email_sent_at=days_ago(5),
             review_status=ReviewStatus.RECEIVED if n == 1 else ReviewStatus.PENDING)
    session.commit()
    result = stats.overview_stats(session, "30", NOW)
    assert result["review_rate"] == 25 and result["reviewed"] == 1 and result["sent_in_window"] == 4


def test_outcomes_and_skip_reasons(session):
    seed(session, 1, payment_date=days_ago(1), email_status=EmailStatus.SENT)
    seed(session, 2, payment_date=days_ago(1), email_status=EmailStatus.PENDING)
    seed(session, 3, payment_date=days_ago(1), email_status=EmailStatus.FAILED)
    for n, why in enumerate(["No email address on file"] * 3 + ["Customer has unsubscribed from review emails"] * 2 + ["odd"], start=4):
        seed(session, n, payment_date=days_ago(1), email_status=EmailStatus.SKIPPED, skip_reason=why)
    session.commit()
    result = stats.overview_stats(session, "30", NOW)
    assert result["outcomes"] == {"sent": 1, "skipped": 6, "other": 2} and result["outcomes_total"] == 9
    assert result["skip_reasons"][:2] == [{"label": "No email address", "count": 3}, {"label": "Unsubscribed", "count": 2}]
    assert result["skipped_total"] == 6


def test_charts_over_time_count_sent_emails(session):
    request = seed(session, 1, payment_date=days_ago(20), email_status=EmailStatus.SENT, initial_email_sent_at=days_ago(1))
    session.add(EmailLog(review_request_id=request.id, kind="initial", mode="outbox", recipient="a@b.c", subject="s",
                         body_text="t", body_html="h", status="sent", created_at=days_ago(1)))
    session.add(EmailLog(review_request_id=request.id, kind="reminder", mode="outbox", recipient="a@b.c", subject="s",
                         body_text="t", body_html="h", status="failed", created_at=days_ago(1)))  # failed: not counted
    session.commit()
    result = stats.overview_stats(session, "30", NOW)
    assert sum(result["bars"]["values"]) == 1 and result["bars"]["values"][-1] == 1  # recent = last bar
    assert sum(result["line"]["values"]) == 1
    assert len(result["line"]["values"]) == len(result["line"]["labels"]) == 30


def test_the_queue_numbers_ignore_the_window(session):
    seed(session, 1, payment_date=days_ago(300), email_status=EmailStatus.PENDING)
    seed(session, 2, payment_date=days_ago(300), email_status=EmailStatus.FAILED)
    seed(session, 3, payment_date=days_ago(300), email_status=EmailStatus.SENT, reminder_status=ReminderStatus.PENDING,
         reminder_due_at=days_ago(1))
    seed(session, 4, payment_date=days_ago(300), email_status=EmailStatus.SENT, reminder_status=ReminderStatus.PENDING,
         reminder_due_at=NOW + timedelta(days=3))
    session.commit()
    queue = stats.overview_stats(session, "7", NOW)["queue"]
    assert (queue["waiting"], queue["failed"], queue["reminders_scheduled"], queue["reminders_due"], queue["customers"]) == (1, 1, 2, 1, 4)
