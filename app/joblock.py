"""One sync or email run at a time, even when several copies of the app are running.

A row in job_locks is the lock. It is taken by writing our own token into it,
and it expires by itself, so a copy that dies in the middle of a run cannot
block the others for ever. A memory lock would not do: on a serverless host two
copies can run side by side, and both would email the same customer.
"""

import logging
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from sqlalchemy import or_, update
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

from app.models import JobLock

logger = logging.getLogger(__name__)

JOBS = "jobs"  # sync and email runs share one lock: both apply the eligibility rules
# Longer than any host lets a single request run. A long local run renews it.
LEASE = timedelta(minutes=10)


def _now() -> datetime:
    """Real time: how long a run may take has nothing to do with the demo clock."""
    return datetime.now(timezone.utc)


class Lease:
    def __init__(self, session_factory: sessionmaker[Session], name: str, token: str):
        self._session_factory = session_factory
        self.name = name
        self.token = token

    def acquire(self) -> bool:
        try:
            with self._session_factory() as session:
                if session.get(JobLock, self.name) is None:
                    session.add(JobLock(name=self.name, owner=None, expires_at=_now()))
                    try:
                        session.commit()
                    except IntegrityError:  # another copy created the row first
                        session.rollback()
                now = _now()
                taken = session.execute(
                    update(JobLock)
                    .where(JobLock.name == self.name, or_(JobLock.owner.is_(None), JobLock.expires_at < now))
                    .values(owner=self.token, expires_at=now + LEASE)
                )
                session.commit()
                return taken.rowcount == 1
        except OperationalError as exc:
            if "locked" not in str(exc).lower():
                raise  # a real database problem, not a busy one
            logger.info("Could not take the %s lock; SQLite is being written to", self.name)
            return False

    def renew(self) -> bool:
        """Keep the lock. False means it expired and someone else has it: stop."""
        with self._session_factory() as session:
            kept = session.execute(
                update(JobLock)
                .where(JobLock.name == self.name, JobLock.owner == self.token)
                .values(expires_at=_now() + LEASE)
            )
            session.commit()
            return kept.rowcount == 1

    def release(self) -> None:
        try:
            with self._session_factory() as session:
                session.execute(
                    update(JobLock)
                    .where(JobLock.name == self.name, JobLock.owner == self.token)
                    .values(owner=None)
                )
                session.commit()
        except Exception:  # it will expire by itself
            logger.exception("Could not release the %s lock", self.name)


@contextmanager
def job_lock(session_factory: sessionmaker[Session], name: str = JOBS) -> Iterator[Lease | None]:
    """Yields the lease, or None if another run holds it."""
    lease = Lease(session_factory, name, secrets.token_hex(16))
    if not lease.acquire():
        yield None
        return
    try:
        yield lease
    finally:
        lease.release()
