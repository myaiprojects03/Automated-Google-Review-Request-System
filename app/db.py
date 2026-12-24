"""Database engine and session helpers."""

from collections.abc import Iterator
from pathlib import Path

from fastapi import Request
from sqlalchemy import Connection, Engine, create_engine, event, inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.config import PROJECT_ROOT
from app.models import Base


def make_engine(database_url: str) -> Engine:
    url = make_url(database_url)
    connect_args: dict = {}

    if url.get_backend_name() == "sqlite":
        connect_args["check_same_thread"] = False  # the scheduler uses another thread
        # Resolve relative file paths against the project folder, not the
        # current directory, so the same database is used wherever we start from.
        if url.database and url.database != ":memory:":
            path = Path(url.database)
            if not path.is_absolute():
                path = PROJECT_ROOT / path
            path.parent.mkdir(parents=True, exist_ok=True)
            url = url.set(database=str(path))

    options: dict = {}
    if url.get_backend_name() == "postgresql":
        # Hosted Postgres is usually reached through a connection pooler, which
        # cannot keep prepared statements, and it drops idle connections.
        connect_args = {"prepare_threshold": None, "connect_timeout": 10}
        options = {"pool_pre_ping": True, "pool_recycle": 300}

    engine = create_engine(url, connect_args=connect_args, **options)

    if url.get_backend_name() == "sqlite":

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")  # SQLite ignores foreign keys by default
            cursor.execute("PRAGMA journal_mode=WAL")  # readers do not block the writer
            cursor.close()

    return engine


_SCHEMA_LOCK = 4_810_225  # any fixed number; names our lock in Postgres


def init_db(engine: Engine) -> None:
    """Create any missing tables and columns. Existing data is left alone."""
    with engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            # Several copies can start at once; only one may create the tables.
            connection.execute(text(f"SELECT pg_advisory_xact_lock({_SCHEMA_LOCK})"))
        Base.metadata.create_all(connection)
        upgrade_schema(connection)


def upgrade_schema(connection: Connection) -> None:
    """Add columns that were introduced after a table was first created.

    create_all() only creates missing tables, so a database made by an earlier
    version would lack new columns. This is a small stand-in for a migration
    tool. It can only add columns, and a new required column must have a
    server default.
    """
    inspector = inspect(connection)
    for table in Base.metadata.sorted_tables:
        if not inspector.has_table(table.name):
            continue
        existing = {column["name"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing:
                continue
            parts = [
                f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}"',
                column.type.compile(dialect=connection.dialect),
            ]
            if column.server_default is not None:
                default = column.server_default.arg
                parts.append(f"DEFAULT {getattr(default, 'text', default)}")
            if not column.nullable:
                if column.server_default is None:
                    raise RuntimeError(f"Cannot add required column {table.name}.{column.name} without a default")
                parts.append("NOT NULL")
            connection.execute(text(" ".join(parts)))


def get_session(request: Request) -> Iterator[Session]:
    """FastAPI dependency: one session per request."""
    with request.app.state.session_factory() as session:
        yield session
