"""Admin login: one shared password, a signed expiring cookie, CSRF tokens.

Design notes
- No sessions are stored. The cookie carries an expiry and a random value,
  signed with a key derived from SECRET_KEY *and* ADMIN_PASSWORD, so changing
  the password signs everyone out.
- Fails closed: if ADMIN_PASSWORD or SECRET_KEY is empty, nobody can log in.
- Cookie is HttpOnly and SameSite=Lax, and Secure when BASE_URL is https.
  Lax (not Strict) is needed so the redirect back from Intuit is still signed in.
- Every dashboard form carries a CSRF token tied to the session.
- Repeated wrong passwords are throttled, per client address and overall.
- Session lifetimes use real time, never the demo clock.
"""

import base64
import hashlib
import hmac
import json
import secrets
import threading
import time
from dataclasses import dataclass
from urllib.parse import urlparse

from fastapi import Request
from sqlalchemy import delete, select, true
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.models import LoginFailure

SESSION_COOKIE = "admin_session"
FLASH_COOKIE = "flash"
SESSION_SECONDS = 8 * 60 * 60

MAX_FAILURES_PER_CLIENT = 5
MAX_FAILURES_OVERALL = 30
THROTTLE_WINDOW_SECONDS = 15 * 60


class NotAuthenticated(Exception):
    """The request needs a logged-in admin."""


class CsrfFailed(Exception):
    """A state-changing request did not carry a valid CSRF token."""


@dataclass(frozen=True)
class AdminSession:
    nonce: str
    expires_at: int


# --- keys and signatures ---------------------------------------------------------


def login_enabled(settings: Settings) -> bool:
    return bool(settings.admin_password.get_secret_value() and settings.secret_key.get_secret_value())


def _session_key(settings: Settings) -> bytes:
    """Depends on the password too, so changing ADMIN_PASSWORD invalidates old cookies."""
    return hmac.new(
        settings.secret_key.get_secret_value().encode(),
        b"session:" + settings.admin_password.get_secret_value().encode(),
        hashlib.sha256,
    ).digest()


def _sign(key: bytes, message: str) -> str:
    return hmac.new(key, message.encode(), hashlib.sha256).hexdigest()


def password_matches(settings: Settings, candidate: str) -> bool:
    expected = settings.admin_password.get_secret_value()
    if not expected or not login_enabled(settings):
        return False
    # Compare fixed-length digests so the comparison time reveals nothing.
    return hmac.compare_digest(
        hashlib.sha256(candidate.encode()).digest(), hashlib.sha256(expected.encode()).digest()
    )


# --- sessions --------------------------------------------------------------------


def issue_session(settings: Settings) -> str:
    nonce = secrets.token_hex(16)
    expires_at = int(time.time()) + SESSION_SECONDS
    body = f"{expires_at}.{nonce}"
    return f"{body}.{_sign(_session_key(settings), body)}"


def read_session(settings: Settings, token: str | None) -> AdminSession | None:
    if not token or not login_enabled(settings):
        return None
    parts = token.split(".")
    if len(parts) != 3 or not parts[0].isdigit():
        return None
    expires, nonce, signature = parts
    if not hmac.compare_digest(_sign(_session_key(settings), f"{expires}.{nonce}"), signature):
        return None
    if int(expires) < time.time():
        return None
    return AdminSession(nonce=nonce, expires_at=int(expires))


def csrf_token(settings: Settings, session: AdminSession) -> str:
    return _sign(_session_key(settings), f"csrf:{session.nonce}")[:40]


def cookie_options(settings: Settings, max_age: int | None = None) -> dict:
    return {
        "httponly": True,
        "samesite": "lax",
        "secure": settings.base_url.lower().startswith("https://"),
        "path": "/",
        **({"max_age": max_age} if max_age is not None else {}),
    }


# --- request dependencies ----------------------------------------------------------


def current_session(request: Request) -> AdminSession | None:
    return read_session(request.app.state.settings, request.cookies.get(SESSION_COOKIE))


def require_admin(request: Request) -> AdminSession:
    """Dependency for every page that is not public."""
    session = current_session(request)
    if session is None:
        raise NotAuthenticated()
    request.state.admin = session
    return session


async def require_csrf(request: Request) -> None:
    """Dependency for dashboard forms: the hidden token must match this session."""
    settings = request.app.state.settings
    session = current_session(request)
    if session is None:
        raise NotAuthenticated()
    sent = request.headers.get("x-csrf-token")
    if sent is None:
        form = await request.form()
        sent = form.get("csrf_token")
    if not isinstance(sent, str) or not hmac.compare_digest(sent, csrf_token(settings, session)):
        raise CsrfFailed()


def safe_next(target: str | None) -> str:
    """Only allow a redirect to a path on this site (never to another site)."""
    if not target or not target.startswith("/") or target.startswith("//") or "\\" in target:
        return "/dashboard"
    parsed = urlparse(target)
    if parsed.scheme or parsed.netloc or target.startswith("/login"):
        return "/dashboard"
    return target


# --- one-time messages shown after an action --------------------------------------


def make_flash(settings: Settings, kind: str, text: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"k": kind, "t": text[:300]}).encode()).decode()
    return f"{payload}.{_sign(_session_key(settings), 'flash:' + payload)}"


def read_flash(settings: Settings, token: str | None) -> tuple[str, str] | None:
    if not token or "." not in token or not login_enabled(settings):
        return None
    payload, _, signature = token.rpartition(".")
    if not hmac.compare_digest(_sign(_session_key(settings), "flash:" + payload), signature):
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(payload.encode()))
        kind, text = str(data["k"]), str(data["t"])
    except (ValueError, KeyError, TypeError):
        return None
    return (kind if kind in {"ok", "error"} else "ok", text)


# --- slowing down password guessing -------------------------------------------------


class LoginThrottle:
    """In-memory failure counter. Resets on restart, which is fine for one admin."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: dict[str, list[float]] = {}

    def _recent(self, key: str, now: float) -> list[float]:
        recent = [t for t in self._failures.get(key, []) if now - t < THROTTLE_WINDOW_SECONDS]
        self._failures[key] = recent
        return recent

    def seconds_locked(self, client: str) -> int:
        """0 if this client may try now, else how long to wait."""
        now = self._clock()
        with self._lock:
            waits = []
            for key, limit in ((f"c:{client}", MAX_FAILURES_PER_CLIENT), ("all", MAX_FAILURES_OVERALL)):
                recent = self._recent(key, now)
                if len(recent) >= limit:
                    waits.append(int(THROTTLE_WINDOW_SECONDS - (now - recent[0])) + 1)
            return max(waits, default=0)

    def record_failure(self, client: str) -> None:
        now = self._clock()
        with self._lock:
            for key in (f"c:{client}", "all"):
                self._recent(key, now).append(now)

    def record_success(self, client: str) -> None:
        with self._lock:
            self._failures.pop(f"c:{client}", None)


class DatabaseLoginThrottle:
    """The same limits, counted in the database, for when copies share no memory."""

    def __init__(self, session_factory: sessionmaker[Session], clock=time.time):
        self._session_factory = session_factory
        self._clock = clock  # wall-clock time: every copy must agree on it

    def seconds_locked(self, client: str) -> int:
        now = self._clock()
        since = now - THROTTLE_WINDOW_SECONDS
        with self._session_factory() as session:
            session.execute(delete(LoginFailure).where(LoginFailure.failed_at <= since))
            session.commit()
            waits = []
            for condition, limit in (
                (LoginFailure.client == client, MAX_FAILURES_PER_CLIENT),
                (true(), MAX_FAILURES_OVERALL),
            ):
                recent = session.scalars(
                    select(LoginFailure.failed_at).where(condition).order_by(LoginFailure.failed_at).limit(limit)
                ).all()
                if len(recent) >= limit:
                    waits.append(int(THROTTLE_WINDOW_SECONDS - (now - recent[0])) + 1)
            return max(waits, default=0)

    def record_failure(self, client: str) -> None:
        with self._session_factory() as session:
            session.add(LoginFailure(client=client, failed_at=self._clock()))
            session.commit()

    def record_success(self, client: str) -> None:
        with self._session_factory() as session:
            session.execute(delete(LoginFailure).where(LoginFailure.client == client))
            session.commit()
