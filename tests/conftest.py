import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app import clock
from app.config import Settings
from app.db import init_db, make_engine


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


@pytest.fixture
def settings(tmp_path):
    """Settings for tests: ignores the real .env and uses temporary files."""
    return Settings(
        _env_file=None,
        database_url=f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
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
