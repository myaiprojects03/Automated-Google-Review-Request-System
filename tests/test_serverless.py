"""Running where no process stays alive (Vercel): settings, the timer address,
the database lock, and things that must be shared between copies of the app."""

import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from logging.handlers import RotatingFileHandler

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app import clock, joblock, startup_checks
from app.auth import MAX_FAILURES_PER_CLIENT, THROTTLE_WINDOW_SECONDS, DatabaseLoginThrottle
from app.config import Settings
from app.joblock import job_lock
from app.main import create_app
from app.models import Customer, EmailLog, JobLock
from app.sources.base import InvoiceRecord
from app.sources.simulated import Simulator, customer_ref, invoice_ref
from app.sync import run_sync

SECRET = "outside-timer-secret-1234"
BEARER = {"Authorization": f"Bearer {SECRET}"}


@pytest.fixture
def factory(engine):
    return sessionmaker(engine, expire_on_commit=False)


def _on_vercel(**values) -> Settings:
    return Settings(_env_file=None, vercel=True, **values)


# --- settings ------------------------------------------------------------------


@pytest.mark.parametrize("given", ["postgres://u:p@host/db", "postgresql://u:p@host/db"])
def test_postgres_addresses_from_hosts_use_the_installed_driver(given):
    assert Settings(_env_file=None, database_url=given).database_url == "postgresql+psycopg://u:p@host/db"


def test_vercel_fills_in_the_address_and_proxy():
    settings = _on_vercel(vercel_project_production_url="reviews.vercel.app")
    assert settings.base_url == "https://reviews.vercel.app"
    assert settings.qb_redirect_uri == "https://reviews.vercel.app/qb/callback"
    assert settings.trusted_proxy_hops == 1


def test_an_address_that_was_set_wins_over_vercels():
    settings = _on_vercel(vercel_project_production_url="reviews.vercel.app", base_url="https://reviews.example.com")
    assert settings.base_url == "https://reviews.example.com"


def _good_vercel_settings(**changes) -> Settings:
    values = {
        "vercel_project_production_url": "reviews.vercel.app",
        "database_url": "postgresql://u:p@host/db",
        "admin_password": "a-long-admin-password",
        "secret_key": "k" * 48,
        "cron_secret": SECRET,
        **changes,
    }
    return _on_vercel(**values)


def test_good_vercel_settings_pass():
    assert startup_checks.problems(_good_vercel_settings()) == []


@pytest.mark.parametrize(
    "changes, expected",
    [
        ({"database_url": "sqlite:///./data/app.db"}, "Postgres"),
        ({"cron_secret": ""}, "CRON_SECRET"),
        ({"cron_secret": "short"}, "CRON_SECRET"),
        ({"vercel_project_production_url": ""}, "public address"),
    ],
)
def test_vercel_settings_that_cannot_work_are_named(changes, expected):
    found = startup_checks.problems(_good_vercel_settings(**changes))
    assert len(found) == 1 and expected in found[0]


# --- the timer address -----------------------------------------------------------


def _paid_invoice(factory, name="Ali Khan", email="ali@example.com"):
    with factory() as session:
        simulator = Simulator(session)
        customer = simulator.create_customer(name, email)
        invoice = invoice_ref(simulator.create_invoice(customer_ref(customer.id), 5000).id)
        simulator.pay_invoice(invoice)
        session.commit()


def _emails(factory):
    with factory() as session:
        return session.scalars(select(EmailLog)).all()


def _timer_app(settings, secret=SECRET):
    changed = settings.model_copy(update={"cron_secret": SecretStr(secret)})
    return create_app(changed, start_background_jobs=False)


def test_the_timer_address_does_not_exist_without_a_secret(settings):
    with TestClient(create_app(settings, start_background_jobs=False)) as client:
        assert client.get("/cron/run").status_code == 404


@pytest.mark.parametrize("header", [{}, {"Authorization": "Bearer wrong"}, {"Authorization": SECRET}])
def test_the_timer_address_needs_the_secret(settings, factory, header):
    _paid_invoice(factory)
    with TestClient(_timer_app(settings)) as client:
        assert client.get("/cron/run", headers=header).status_code == 401
    assert _emails(factory) == []


@pytest.mark.parametrize("method", ["get", "post"])
def test_the_timer_sends_the_email_without_anyone_logged_in(settings, factory, method):
    _paid_invoice(factory)
    with TestClient(_timer_app(settings)) as client:
        client.cookies.clear()
        first = getattr(client, method)("/cron/run", headers=BEARER)
        second = getattr(client, method)("/cron/run", headers=BEARER)
    assert first.status_code == 200 and first.json()["emails"]["status"] == "ok"
    assert second.status_code == 200
    assert len(_emails(factory)) == 1  # calling it again sends nothing more


# --- the database lock ------------------------------------------------------------


def test_only_one_holder_at_a_time(factory):
    with job_lock(factory) as first:
        with job_lock(factory) as second:
            assert first is not None and second is None
    with job_lock(factory) as third:
        assert third is not None


def test_an_abandoned_lock_expires_and_its_old_owner_is_told_to_stop(factory):
    """A copy that was killed mid-run must not block everyone for ever."""
    with job_lock(factory) as dead:
        with factory() as session:
            session.get(JobLock, joblock.JOBS).expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            session.commit()
        with job_lock(factory) as taker:
            assert taker is not None
            assert dead.renew() is False
            assert taker.renew() is True


def test_the_lock_is_released_after_an_error(factory):
    with pytest.raises(RuntimeError):
        with job_lock(factory):
            raise RuntimeError("boom")
    with job_lock(factory) as again:
        assert again is not None


# --- things copies of the app must share -----------------------------------------


@pytest.fixture
def serverless(settings, monkeypatch):
    """A serverless copy of the app. The startup check is set aside so that these
    tests also run on SQLite."""
    monkeypatch.setattr(startup_checks, "problems", lambda _settings: [])
    changed = settings.model_copy(update={"vercel": True, "trusted_proxy_hops": 1})

    def build():
        return create_app(changed)  # background jobs asked for, as in production

    return build


def test_no_timer_of_its_own_and_no_log_file(serverless):
    app = serverless()
    with TestClient(app) as client:
        assert client.get("/health").status_code == 200
        ours = [h for h in logging.getLogger().handlers if getattr(h, "_review_app", False)]
        assert ours and not any(isinstance(h, RotatingFileHandler) for h in ours)
        assert not app.state.settings.log_dir.exists()


def test_password_blocking_counts_across_copies(serverless):
    def wrong(client):
        return client.post("/login", data={"password": "nope"}, headers={"X-Forwarded-For": "203.0.113.5"})

    with TestClient(serverless()) as one, TestClient(serverless()) as two:
        one.cookies.clear()
        two.cookies.clear()
        for n in range(MAX_FAILURES_PER_CLIENT):
            assert wrong(one if n % 2 else two).status_code == 401
        assert wrong(one).status_code == 429 and wrong(two).status_code == 429


def test_the_database_throttle_forgets_after_the_window_and_on_success(factory):
    now = [1_000_000.0]
    throttle = DatabaseLoginThrottle(factory, clock=lambda: now[0])
    for _ in range(MAX_FAILURES_PER_CLIENT):
        throttle.record_failure("a")
    assert throttle.seconds_locked("a") == THROTTLE_WINDOW_SECONDS + 1
    assert throttle.seconds_locked("b") == 0

    throttle.record_success("a")
    assert throttle.seconds_locked("a") == 0

    for _ in range(MAX_FAILURES_PER_CLIENT):
        throttle.record_failure("a")
    now[0] += THROTTLE_WINDOW_SECONDS + 1
    assert throttle.seconds_locked("a") == 0


def test_a_clock_moved_in_one_copy_is_seen_by_another(serverless):
    with TestClient(serverless()) as one, TestClient(serverless()) as two:
        assert one.post("/sim/clock/advance", json={"days": 30}).status_code == 200
        clock.reset()  # as if the second copy had its own memory
        assert two.get("/sim/state").json()["clock"]["days_ahead"] == 30


# --- values too long for a Postgres column ---------------------------------------


def test_very_long_names_and_addresses_are_cut_to_fit(settings, factory):
    """QuickBooks allows longer names than the column; Postgres would refuse them."""
    record = InvoiceRecord(
        invoice_id="I-LONG", customer_id="C-LONG", customer_name="N" * 500,
        customer_email="e" * 400 + "@example.com", total=Decimal("10"), balance=Decimal("0"),
        payment_dates=(datetime.now(timezone.utc),), last_updated=datetime.now(timezone.utc), voided=False,
    )

    class OneRecord:
        name = "quickbooks"

        def list_changed_invoices(self, since):
            return [record]

    result = run_sync(settings, factory, OneRecord())

    assert result.status == "ok" and result.skipped == 1  # an address that long is not valid
    with factory() as session:
        customer = session.scalars(select(Customer)).one()
    assert len(customer.name) == 200 and len(customer.email) == 320
