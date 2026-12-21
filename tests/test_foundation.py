from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from app import clock
from app.config import Settings
from app.db import make_engine
from app.events import log_event
from app.main import create_app
from app.models import (
    ActivityLog,
    Customer,
    EmailStatus,
    ReminderStatus,
    ReviewRequest,
    ReviewStatus,
)


def make_customer(session, qb_id="C1"):
    customer = Customer(qb_customer_id=qb_id, name="Ali Khan", email="ali@example.com")
    session.add(customer)
    session.commit()
    return customer


# --- settings ---------------------------------------------------------------


def test_settings_defaults_match_the_scope():
    s = Settings(_env_file=None)
    assert s.reminder_after_days == 7
    assert s.suppression_months == 6
    assert s.qb_mode == "simulated"
    assert s.email_mode == "outbox"
    assert s.email_ready is True  # the outbox needs no configuration


def test_settings_read_environment(monkeypatch):
    monkeypatch.setenv("EMAIL_MODE", "smtp")
    monkeypatch.setenv("SMTP_HOST", "smtp.test")
    monkeypatch.setenv("SMTP_USER", "user")
    monkeypatch.setenv("SMTP_PASSWORD", "hunter2-xyz")
    monkeypatch.setenv("SMTP_FROM", "reviews@example.test")
    s = Settings(_env_file=None)
    assert s.smtp_configured is True
    assert s.email_ready is True
    assert s.smtp_password.get_secret_value() == "hunter2-xyz"
    assert "hunter2-xyz" not in repr(s)  # the password must never show up in logs


def test_smtp_mode_without_credentials_is_not_ready(monkeypatch):
    monkeypatch.setenv("EMAIL_MODE", "smtp")
    s = Settings(_env_file=None)
    assert s.email_ready is False


def test_empty_go_live_date_means_none(monkeypatch):
    monkeypatch.setenv("GO_LIVE_DATE", "")
    assert Settings(_env_file=None).go_live_date is None
    monkeypatch.setenv("GO_LIVE_DATE", "2026-12-01")
    assert Settings(_env_file=None).go_live_date.isoformat() == "2026-12-01"


def test_every_variable_in_env_example_is_a_setting():
    """Keeps .env.example and the code from drifting apart again."""
    from pathlib import Path

    example = Path(__file__).resolve().parent.parent / ".env.example"
    names = {
        line.split("=", 1)[0].strip().lower()
        for line in example.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    assert names, "no variables found in .env.example"
    assert names <= set(Settings.model_fields), names - set(Settings.model_fields)


# --- tables -----------------------------------------------------------------


def test_tables_and_scope_fields_exist(engine):
    inspector = inspect(engine)
    assert set(inspector.get_table_names()) >= {"customers", "review_requests", "activity_log"}
    request_columns = {c["name"] for c in inspector.get_columns("review_requests")}
    assert {
        "invoice_id",
        "initial_email_sent_at",
        "reminder_due_at",
        "reminder_status",
        "review_status",
        "review_received_at",
    } <= request_columns
    assert "next_eligible_at" in {c["name"] for c in inspector.get_columns("customers")}


def test_same_invoice_cannot_be_saved_twice(session):
    customer = make_customer(session)
    session.add(ReviewRequest(invoice_id="INV-1", customer_id=customer.id))
    session.commit()

    session.add(ReviewRequest(invoice_id="INV-1", customer_id=customer.id))
    with pytest.raises(IntegrityError):
        session.commit()


def test_same_qb_customer_cannot_be_saved_twice(session):
    make_customer(session, "C1")
    session.add(Customer(qb_customer_id="C1", name="Duplicate", email=None))
    with pytest.raises(IntegrityError):
        session.commit()


def test_request_must_belong_to_a_real_customer(session):
    session.add(ReviewRequest(invoice_id="INV-2", customer_id=9999))
    with pytest.raises(IntegrityError):
        session.commit()


def test_new_request_starts_with_safe_defaults(session):
    customer = make_customer(session)
    request = ReviewRequest(invoice_id="INV-3", customer_id=customer.id)
    session.add(request)
    session.commit()
    assert request.email_status is EmailStatus.PENDING
    assert request.review_status is ReviewStatus.PENDING
    assert request.reminder_status is None
    assert request.email_attempts == 0


def test_statuses_are_stored_as_plain_text(session, engine):
    customer = make_customer(session)
    session.add(
        ReviewRequest(
            invoice_id="INV-4",
            customer_id=customer.id,
            email_status=EmailStatus.SENT,
            reminder_status=ReminderStatus.PENDING,
        )
    )
    session.commit()
    with engine.connect() as conn:
        row = conn.exec_driver_sql(
            "SELECT email_status, reminder_status FROM review_requests"
        ).one()
    assert tuple(row) == ("sent", "pending")


def test_invalid_status_is_rejected_by_the_database(session, engine):
    customer = make_customer(session)
    session.add(ReviewRequest(invoice_id="INV-5", customer_id=customer.id))
    session.commit()
    with engine.begin() as conn:
        with pytest.raises(IntegrityError):
            conn.exec_driver_sql("UPDATE review_requests SET email_status = 'bogus'")


# --- time handling ----------------------------------------------------------


def test_datetimes_round_trip_as_timezone_aware_utc(session):
    customer = make_customer(session)
    sent = datetime(2026, 12, 1, 9, 30, tzinfo=timezone.utc)
    session.add(
        ReviewRequest(invoice_id="INV-6", customer_id=customer.id, initial_email_sent_at=sent)
    )
    session.commit()
    session.expire_all()

    loaded = session.scalar(select(ReviewRequest).where(ReviewRequest.invoice_id == "INV-6"))
    assert loaded.initial_email_sent_at == sent
    assert loaded.initial_email_sent_at.tzinfo is not None
    # Comparing with the app clock must not raise "naive vs aware" errors.
    assert loaded.initial_email_sent_at < clock.now() + timedelta(days=1)


def test_other_timezones_are_converted_to_utc(session):
    customer = make_customer(session)
    plus_five = timezone(timedelta(hours=5))
    session.add(
        ReviewRequest(
            invoice_id="INV-7",
            customer_id=customer.id,
            initial_email_sent_at=datetime(2026, 12, 1, 14, 0, tzinfo=plus_five),
        )
    )
    session.commit()
    session.expire_all()
    loaded = session.scalar(select(ReviewRequest).where(ReviewRequest.invoice_id == "INV-7"))
    assert loaded.initial_email_sent_at == datetime(2026, 12, 1, 9, 0, tzinfo=timezone.utc)


def test_naive_datetimes_are_refused(session):
    customer = make_customer(session)
    session.add(
        ReviewRequest(
            invoice_id="INV-8",
            customer_id=customer.id,
            initial_email_sent_at=datetime(2026, 12, 1, 9, 30),
        )
    )
    with pytest.raises(Exception, match="Naive datetime"):
        session.commit()


# --- activity log -----------------------------------------------------------


def test_log_event_saves_an_entry(session):
    log_event(session, "error", "email_failed", "SMTP refused", invoice_id="INV-9")
    session.commit()
    entry = session.scalar(select(ActivityLog))
    assert (entry.level, entry.event, entry.invoice_id) == ("error", "email_failed", "INV-9")
    assert entry.created_at.tzinfo is not None


def test_log_event_rejects_unknown_levels(session):
    with pytest.raises(ValueError):
        log_event(session, "loud", "x", "y")


# --- app --------------------------------------------------------------------


def test_health_check(settings):
    with TestClient(create_app(settings, start_background_jobs=False)) as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "database": "ok",
        "qb_mode": "simulated",
        "email_mode": "outbox",
        "email_ready": True,
    }


def test_app_creates_database_and_log_file_on_startup(settings):
    with TestClient(create_app(settings, start_background_jobs=False)):
        pass
    assert (settings.log_dir / "app.log").exists()
    engine = make_engine(settings.database_url)
    assert inspect(engine).has_table("review_requests")
    engine.dispose()
