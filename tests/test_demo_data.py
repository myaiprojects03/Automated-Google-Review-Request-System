"""The example-data loader: what it produces, and when it refuses."""

from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

from app import clock
from app.main import create_app
from app.models import Customer, EmailStatus, ReminderStatus, ReviewRequest, ReviewStatus
from app.sources.simulated import SimulatedSource
from app.sync import run_sync
from scripts.load_demo_data import Refused, load


@pytest.fixture
def factory(engine):
    return sessionmaker(engine, expire_on_commit=False)


def _requests_by_customer(factory):
    with factory() as session:
        rows = session.execute(
            select(Customer.name, ReviewRequest)
            .join(ReviewRequest, ReviewRequest.customer_id == Customer.id)
            .order_by(ReviewRequest.id)
        ).all()
    found = {}
    for name, request in rows:
        found.setdefault(name, []).append(request)
    return found


def test_the_story_shows_every_state_the_dashboard_has(settings, factory):
    counts = load(settings, factory)
    requests = _requests_by_customer(factory)

    assert counts["emails_sent"] == 7
    maria_first, maria_second = requests["Maria Gonzalez"]
    assert maria_first.review_status is ReviewStatus.RECEIVED
    assert maria_first.reminder_status is ReminderStatus.CANCELLED
    assert maria_second.email_status is EmailStatus.SKIPPED

    [james] = requests["James Okafor"]
    assert james.reminder_status is ReminderStatus.SENT and james.review_status is ReviewStatus.PENDING
    [ahmed] = requests["Ahmed Hassan"]
    assert ahmed.reminder_status is ReminderStatus.PENDING
    [daniel] = requests["Daniel Kim"]
    assert daniel.reminder_status is ReminderStatus.SENT and daniel.review_status is ReviewStatus.RECEIVED
    [grace] = requests["Grace Mwangi"]
    assert grace.reminder_status is ReminderStatus.CANCELLED
    for name in ("Linda Chen", "Tom Becker"):
        assert requests[name][0].email_status is EmailStatus.SKIPPED
    # Partly paid and unpaid invoices never become requests.
    assert "Oliver Smith" not in requests and "Nina Petrova" not in requests


def test_reminders_are_dated_seven_days_after_the_first_email(settings, factory):
    load(settings, factory)
    [james] = _requests_by_customer(factory)["James Okafor"]
    assert (james.reminder_sent_at - james.initial_email_sent_at).days == 7


def test_the_clock_is_back_to_today_and_a_later_sync_adds_nothing(settings, factory):
    load(settings, factory)
    assert clock.get_offset() == timedelta(0)

    with factory() as session:
        before = session.scalar(select(func.count()).select_from(ReviewRequest))
    result = run_sync(settings, factory, SimulatedSource(factory))
    with factory() as session:
        after = session.scalar(select(func.count()).select_from(ReviewRequest))
    assert result.status == "ok" and after == before


def test_the_dashboard_pages_open_with_the_example_data(settings, factory):
    load(settings, factory)
    with TestClient(create_app(settings, start_background_jobs=False)) as client:
        for path in ("/dashboard", "/dashboard/customers", "/dashboard/requests", "/dashboard/emails"):
            assert client.get(path).status_code == 200, path
        assert "James Okafor" in client.get("/dashboard/customers").text


def test_running_it_twice_changes_nothing(settings, factory):
    load(settings, factory)
    with pytest.raises(Refused, match="already has records"):
        load(settings, factory)


@pytest.mark.parametrize(
    "changes, expected", [({"qb_mode": "sandbox"}, "QB_MODE"), ({"email_mode": "smtp"}, "EMAIL_MODE")]
)
def test_it_refuses_real_quickbooks_and_real_email(settings, factory, changes, expected):
    with pytest.raises(Refused, match=expected):
        load(settings.model_copy(update=changes), factory)
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(Customer)) == 0
