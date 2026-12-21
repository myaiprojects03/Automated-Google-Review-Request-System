import pytest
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
