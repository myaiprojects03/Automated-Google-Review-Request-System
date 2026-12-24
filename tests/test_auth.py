"""Phase 5: the admin login and the locks on every non-public page."""

import re
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app import auth
from app.auth import LoginThrottle, issue_session, read_session
from app.main import create_app
from tests.conftest import ADMIN_PASSWORD


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings, start_background_jobs=False), follow_redirects=False) as client:
        yield client


@pytest.fixture
def anon(client):
    client.cookies.clear()
    return client


def csrf_of(client):
    page = client.get("/dashboard/tools")
    return re.search(r'name="csrf_token" value="([0-9a-f]+)"', page.text).group(1)


# --- everything private is locked ------------------------------------------------------

PRIVATE_GET = [
    "/requests", "/log", "/emails", "/sync/status", "/sim/state",
    "/dashboard", "/dashboard/requests", "/dashboard/requests/1", "/dashboard/customers",
    "/dashboard/customers/1", "/dashboard/emails", "/dashboard/log", "/dashboard/tools", "/",
    "/dashboard/requests/export.csv", "/dashboard?range=all",
]
PRIVATE_POST = [
    "/sync/run", "/emails/run", "/sim/customers", "/sim/invoices", "/sim/clock/advance", "/sim/clock/reset",
    "/dashboard/tools/sync", "/dashboard/tools/emails", "/dashboard/tools/sim/customer",
    "/dashboard/tools/sim/clock-advance", "/dashboard/requests/1/review-received", "/dashboard/requests/1/retry",
]


@pytest.mark.parametrize("path", PRIVATE_GET)
def test_private_pages_refuse_visitors_who_are_not_logged_in(anon, path):
    assert anon.get(path).status_code == 401  # a program asking for data gets a clear refusal


@pytest.mark.parametrize("path", PRIVATE_GET)
def test_a_browser_is_sent_to_the_login_page(anon, path):
    response = anon.get(path, headers={"accept": "text/html"})
    assert response.status_code == 303 and response.headers["location"].startswith("/login?next=")


@pytest.mark.parametrize("path", PRIVATE_POST)
def test_private_actions_refuse_visitors_who_are_not_logged_in(anon, path):
    response = anon.post(path, json={}, headers={"accept": "text/html"})
    assert response.status_code == 401


def test_the_page_a_visitor_wanted_is_remembered(anon):
    response = anon.get("/dashboard/requests?status=sent", headers={"accept": "text/html"})
    assert response.headers["location"] == "/login?next=%2Fdashboard%2Frequests%3Fstatus%3Dsent"


def test_only_the_intended_pages_are_public(anon):
    assert anon.get("/health").status_code == 200
    assert anon.get("/login").status_code == 200
    assert anon.get("/unsubscribe/not-a-real-link").status_code == 404  # reached the page, rejected the token
    assert anon.post("/unsubscribe/not-a-real-link").status_code == 404


def test_the_interactive_api_docs_are_switched_off(client):
    for path in ["/docs", "/redoc", "/openapi.json"]:
        assert client.get(path).status_code == 404


def test_the_health_page_does_not_reveal_secrets(anon):
    text = anon.get("/health").text
    assert ADMIN_PASSWORD not in text and "test-secret-key" not in text


# --- logging in ------------------------------------------------------------------------


def test_the_right_password_logs_in_with_a_safe_cookie(anon):
    response = anon.post("/login", data={"password": ADMIN_PASSWORD})
    assert response.status_code == 303 and response.headers["location"] == "/dashboard"
    cookie = response.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=lax" in cookie and "max-age=" in cookie
    assert ADMIN_PASSWORD not in cookie
    assert anon.get("/dashboard").status_code == 200


def test_a_wrong_password_is_refused_and_logged(anon):
    response = anon.post("/login", data={"password": "nope"})
    assert response.status_code == 401 and "not correct" in response.text
    assert "set-cookie" not in response.headers
    assert anon.get("/dashboard").status_code == 401
    with anon.app.state.session_factory() as session:
        from app.models import ActivityLog
        entries = session.query(ActivityLog).filter_by(event="login_failed").all()
    assert len(entries) == 1 and "nope" not in entries[0].message


def test_an_empty_or_missing_password_is_refused(anon):
    assert anon.post("/login", data={"password": ""}).status_code == 401
    assert anon.post("/login", data={}).status_code == 401


def test_the_cookie_is_marked_secure_on_an_https_site(settings):
    # a public address needs a long key, or the app refuses to start
    https = settings.model_copy(
        update={"base_url": "https://reviews.example.com", "secret_key": SecretStr("k" * 48)}
    )
    with TestClient(create_app(https, start_background_jobs=False), follow_redirects=False) as client:
        client.cookies.clear()
        response = client.post("/login", data={"password": ADMIN_PASSWORD})
    assert "secure" in response.headers["set-cookie"].lower()


def test_the_cookie_is_not_secure_on_plain_localhost(anon):
    response = anon.post("/login", data={"password": ADMIN_PASSWORD})
    assert "secure" not in response.headers["set-cookie"].lower()


@pytest.mark.parametrize("target", ["https://evil.example", "//evil.example", "/\\evil.example", "javascript:alert(1)", "evil", "/login"])
def test_login_never_redirects_to_another_site(anon, target):
    response = anon.post("/login", data={"password": ADMIN_PASSWORD, "next": target})
    assert response.headers["location"] == "/dashboard"


def test_login_returns_to_the_page_that_was_asked_for(anon):
    response = anon.post("/login", data={"password": ADMIN_PASSWORD, "next": "/dashboard/log?level=error"})
    assert response.headers["location"] == "/dashboard/log?level=error"


def test_the_login_page_for_someone_already_in_goes_to_the_dashboard(client):
    assert client.get("/login").status_code == 303


def test_login_is_closed_when_no_password_is_set(settings):
    for empty in [{"admin_password": SecretStr("")}, {"secret_key": SecretStr("")}]:
        closed = settings.model_copy(update=empty)
        with TestClient(create_app(closed, start_background_jobs=False), follow_redirects=False) as client:
            page = client.get("/login")
            assert "Login is turned off" in page.text
            response = client.post("/login", data={"password": ""})
            assert response.status_code == 503 and "set-cookie" not in response.headers
            assert client.post("/login", data={"password": ADMIN_PASSWORD}).status_code == 503
            assert client.get("/dashboard").status_code == 401


def test_a_cookie_cannot_be_made_without_the_server_secret(settings, anon):
    blank = settings.model_copy(update={"secret_key": SecretStr(""), "admin_password": SecretStr("")})
    forged = issue_session(blank)  # signed with an empty key
    anon.cookies.set(auth.SESSION_COOKIE, forged)
    assert anon.get("/dashboard").status_code == 401


# --- the cookie itself -----------------------------------------------------------------


def test_a_tampered_cookie_is_rejected(settings, anon):
    good = issue_session(settings)
    expires, nonce, signature = good.split(".")
    for bad in [
        f"{expires}.{nonce}.{'0' * len(signature)}",
        f"{int(expires) + 99999}.{nonce}.{signature}",  # extend its own life
        f"{expires}.other-nonce.{signature}",
        good[:-1],
        "garbage", "", "1.2", "a.b.c", "..",
    ]:
        anon.cookies.set(auth.SESSION_COOKIE, bad)
        assert anon.get("/dashboard").status_code == 401, bad


def test_an_expired_cookie_is_rejected(settings, monkeypatch):
    token = issue_session(settings)
    assert read_session(settings, token) is not None

    just_before = SimpleNamespace(time=lambda: time.time() + auth.SESSION_SECONDS - 60)
    monkeypatch.setattr(auth, "time", just_before)
    assert read_session(settings, token) is not None  # still valid a minute before the end

    after = SimpleNamespace(time=lambda: time.time() + auth.SESSION_SECONDS + 60)
    monkeypatch.setattr(auth, "time", after)
    assert read_session(settings, token) is None


def test_changing_the_password_signs_everyone_out(settings, tmp_path):
    token = issue_session(settings)
    changed = settings.model_copy(update={"admin_password": SecretStr("a-brand-new-password")})
    assert read_session(changed, token) is None
    assert read_session(settings, token) is not None


def test_changing_the_secret_key_signs_everyone_out(settings):
    token = issue_session(settings)
    assert read_session(settings.model_copy(update={"secret_key": SecretStr("another-key")}), token) is None


def test_every_session_is_different(settings):
    assert issue_session(settings) != issue_session(settings)


# --- logout and forms ------------------------------------------------------------------


def test_logout_needs_the_form_token(client):
    assert client.post("/logout").status_code == 403
    assert client.post("/logout", data={"csrf_token": "wrong"}).status_code == 403
    assert client.get("/dashboard").status_code == 200  # still in


def test_logout_ends_the_session(client):
    response = client.post("/logout", data={"csrf_token": csrf_of(client)})
    assert response.status_code == 303 and response.headers["location"] == "/login"
    assert client.get("/dashboard").status_code == 401


def test_a_form_without_its_token_is_refused(client):
    for path in ["/dashboard/tools/sync", "/dashboard/tools/emails", "/dashboard/tools/sim/clock-reset"]:
        assert client.post(path).status_code == 403, path
        assert client.post(path, data={"csrf_token": "0" * 40}).status_code == 403, path


def test_the_token_can_also_come_in_a_header(client):
    assert client.post("/dashboard/tools/emails", headers={"x-csrf-token": csrf_of(client)}).status_code == 303


def test_a_token_from_one_session_does_not_work_in_another(settings):
    app = create_app(settings, start_background_jobs=False)
    with TestClient(app, follow_redirects=False) as first, TestClient(app, follow_redirects=False) as second:
        stolen = csrf_of(first)
        assert second.post("/dashboard/tools/emails", data={"csrf_token": stolen}).status_code == 403


def test_pages_carry_security_headers_and_are_not_cached(client):
    response = client.get("/dashboard")
    assert response.headers["x-frame-options"] == "DENY"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    assert "script-src" not in response.headers["content-security-policy"].replace("default-src 'self'", "")
    assert response.headers["cache-control"] == "no-store"


# --- slowing down guessing -------------------------------------------------------------


def test_five_wrong_passwords_lock_the_door_even_for_the_right_one(anon):
    for _ in range(5):
        assert anon.post("/login", data={"password": "wrong"}).status_code == 401
    locked = anon.post("/login", data={"password": ADMIN_PASSWORD})
    assert locked.status_code == 429 and "Too many" in locked.text and "set-cookie" not in locked.headers
    assert anon.get("/dashboard").status_code == 401


def test_a_correct_login_resets_the_count(anon):
    for _ in range(4):
        anon.post("/login", data={"password": "wrong"})
    assert anon.post("/login", data={"password": ADMIN_PASSWORD}).status_code == 303
    anon.cookies.clear()
    for _ in range(4):
        assert anon.post("/login", data={"password": "wrong"}).status_code == 401


class FakeClock:
    now = 0.0

    def __call__(self):
        return self.now


def test_the_lock_ends_after_the_waiting_time():
    clock = FakeClock()
    throttle = LoginThrottle(clock=clock)
    for _ in range(auth.MAX_FAILURES_PER_CLIENT):
        throttle.record_failure("1.2.3.4")
    assert throttle.seconds_locked("1.2.3.4") > 0
    clock.now = auth.THROTTLE_WINDOW_SECONDS + 1
    assert throttle.seconds_locked("1.2.3.4") == 0


def test_one_clients_failures_do_not_lock_another_out():
    throttle = LoginThrottle(clock=FakeClock())
    for _ in range(auth.MAX_FAILURES_PER_CLIENT):
        throttle.record_failure("1.2.3.4")
    assert throttle.seconds_locked("1.2.3.4") > 0 and throttle.seconds_locked("5.6.7.8") == 0


def test_many_clients_together_trigger_the_overall_lock():
    throttle = LoginThrottle(clock=FakeClock())
    for n in range(auth.MAX_FAILURES_OVERALL):
        throttle.record_failure(f"10.0.0.{n}")
    assert throttle.seconds_locked("192.168.1.1") > 0
