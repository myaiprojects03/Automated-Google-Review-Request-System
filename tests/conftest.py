import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker

from app import clock
from app.config import Settings
from app.db import init_db, make_engine
from app.models import Base


@pytest.fixture(autouse=True)
def _reset_clock():
    """The demo clock is global; make sure no test leaves it moved."""
    clock.reset()
    yield
    clock.reset()


ADMIN_PASSWORD = "test-admin-password"


@pytest.fixture(autouse=True)
def _logged_in_test_clients(monkeypatch):
    """Test clients start out logged in, so tests about other things need not log in.

    Tests about the login itself clear the cookies first (client.cookies.clear()).
    """
    original_enter = TestClient.__enter__

    def enter(self):
        client = original_enter(self)
        settings = getattr(getattr(self.app, "state", None), "settings", None)
        if settings is not None and settings.admin_password.get_secret_value():
            self.post("/login", data={"password": settings.admin_password.get_secret_value()}, follow_redirects=False)
        return client

    monkeypatch.setattr(TestClient, "__enter__", enter)


def _empty_database(tmp_path) -> str:
    """A fresh SQLite file, or the Postgres database named in TEST_DATABASE_URL.

    Set that to run the whole suite against Postgres. Its tables are dropped
    before every test, so the database name must contain "test".
    """
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        return f"sqlite:///{(tmp_path / 'test.db').as_posix()}"
    url = Settings(_env_file=None, database_url=url).database_url
    assert "test" in (make_url(url).database or ""), "TEST_DATABASE_URL must name a test database"
    engine = make_engine(url)
    with engine.begin() as connection:
        # A test that leaves a connection open would otherwise hang the next one.
        connection.execute(text("SET LOCAL lock_timeout = '20s'"))
        Base.metadata.drop_all(connection)
    engine.dispose()
    return url


@pytest.fixture
def settings(tmp_path):
    """Settings for tests: ignores the real .env and uses temporary files."""
    return Settings(
        _env_file=None,
        database_url=_empty_database(tmp_path),
        log_dir=tmp_path / "logs",
        qb_mode="simulated",
        email_mode="outbox",
        secret_key="test-secret-key",
        admin_password=ADMIN_PASSWORD,
    )


@pytest.fixture
def engine(settings):
    engine = make_engine(settings.database_url)
    init_db(engine)
    yield engine
    engine.dispose()


@pytest.fixture
def session(engine):
    with sessionmaker(engine, expire_on_commit=False)() as session:
        yield session
