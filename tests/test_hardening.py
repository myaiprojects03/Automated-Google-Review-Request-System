"""Things that only matter once the app is on a server: stored tokens, startup
checks, the visitor's address behind a proxy, and HTTPS headers."""

from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy.orm import sessionmaker

from app import mailer, secretbox, startup_checks
from app.auth import MAX_FAILURES_PER_CLIENT
from app.main import create_app
from app.models import QBConnection
from app.sources.base import SourceNotReady
from app.sources.quickbooks import QuickBooksAuth

STRONG_PASSWORD = "a-long-admin-password"
STRONG_KEY = "k" * 48


# --- encryption ---------------------------------------------------------------


def test_sealed_value_hides_the_original_and_comes_back():
    sealed = secretbox.seal(STRONG_KEY, "refresh-token-value")
    assert sealed.startswith("enc1:") and "refresh-token-value" not in sealed
    assert secretbox.unseal(STRONG_KEY, sealed) == "refresh-token-value"


def test_sealed_value_cannot_be_read_with_another_key():
    sealed = secretbox.seal(STRONG_KEY, "token")
    with pytest.raises(secretbox.Unreadable):
        secretbox.unseal("another-key", sealed)
    with pytest.raises(secretbox.Unreadable):
        secretbox.unseal("", sealed)


def test_a_damaged_value_is_unreadable_rather_than_a_crash():
    with pytest.raises(secretbox.Unreadable):
        secretbox.unseal(STRONG_KEY, "enc1:not-really-encrypted")


def test_nothing_is_sealed_without_a_key():
    with pytest.raises(ValueError):
        secretbox.seal("", "token")


# --- stored QuickBooks tokens ---------------------------------------------------


@pytest.fixture
def factory(engine):
    return sessionmaker(engine, expire_on_commit=False)


def _qb_settings(settings, **changes):
    return settings.model_copy(
        update={"qb_mode": "sandbox", "qb_client_id": "id", "qb_client_secret": SecretStr("s"), **changes}
    )


def _save_plain_connection(factory):
    """A row as an earlier version of the app wrote it."""
    now = datetime.now(timezone.utc)
    with factory() as session:
        session.add(
            QBConnection(
                id=1, realm_id="9130", access_token="plain-access", refresh_token="plain-refresh",
                access_expires_at=now + timedelta(hours=1), refresh_expires_at=now + timedelta(days=90),
                connected_at=now, updated_at=now,
            )
        )
        session.commit()


def _row(factory):
    with factory() as session:
        return session.get(QBConnection, 1)


def test_plain_tokens_from_an_earlier_version_still_work(settings, factory):
    _save_plain_connection(factory)
    auth = QuickBooksAuth(_qb_settings(settings), factory)
    assert auth.get_valid_access_token() == ("plain-access", "9130")


def test_plain_tokens_are_encrypted_once(settings, factory):
    _save_plain_connection(factory)
    auth = QuickBooksAuth(_qb_settings(settings), factory)

    assert auth.protect_stored_tokens() is True
    stored = _row(factory)
    assert "plain" not in stored.access_token + stored.refresh_token
    assert auth.get_valid_access_token() == ("plain-access", "9130")
    assert auth.protect_stored_tokens() is False  # already done; not encrypted twice


def test_the_app_encrypts_old_tokens_when_it_starts(settings, factory):
    _save_plain_connection(factory)
    app = create_app(_qb_settings(settings), start_background_jobs=False)
    with TestClient(app):
        pass
    assert secretbox.is_sealed(_row(factory).access_token)
    assert secretbox.is_sealed(_row(factory).refresh_token)


def test_a_changed_secret_key_asks_for_a_new_sign_in_and_keeps_the_row(settings, factory):
    _save_plain_connection(factory)
    QuickBooksAuth(_qb_settings(settings), factory).protect_stored_tokens()

    changed = QuickBooksAuth(_qb_settings(settings, secret_key=SecretStr("a-different-key")), factory)
    with pytest.raises(SourceNotReady, match="SECRET_KEY has changed"):
        changed.get_valid_access_token()
    assert _row(factory) is not None  # putting the old key back recovers the connection


def test_without_a_secret_key_intuit_is_not_called(settings, factory):
    """A new refresh token that cannot be saved would be lost for good."""
    calls = []
    client = httpx.Client(transport=httpx.MockTransport(lambda r: calls.append(r) or httpx.Response(200)))
    auth = QuickBooksAuth(_qb_settings(settings, secret_key=SecretStr("")), factory, http=client)
    with pytest.raises(SourceNotReady, match="SECRET_KEY"):
        auth.exchange_code("code", "9130")
    assert calls == []


# --- refusing to start with unsafe settings --------------------------------------


def _public(settings, **changes):
    values = {
        "base_url": "https://reviews.example.com",
        "admin_password": SecretStr(STRONG_PASSWORD),
        "secret_key": SecretStr(STRONG_KEY),
        **changes,
    }
    return settings.model_copy(update=values)


def test_a_local_run_is_not_checked(settings):
    weak = settings.model_copy(update={"admin_password": SecretStr("x"), "secret_key": SecretStr("y")})
    assert startup_checks.problems(weak) == []


def test_good_public_settings_pass(settings):
    assert startup_checks.problems(_public(settings)) == []


@pytest.mark.parametrize(
    "changes, expected",
    [
        ({"admin_password": SecretStr("")}, "ADMIN_PASSWORD"),
        ({"admin_password": SecretStr("short")}, "ADMIN_PASSWORD"),
        ({"admin_password": SecretStr("change-me-please-now")}, "ADMIN_PASSWORD"),
        ({"secret_key": SecretStr("too-short")}, "SECRET_KEY"),
        ({"secret_key": SecretStr("change-me-to-long-random-text")}, "SECRET_KEY"),
        ({"base_url": "http://reviews.example.com"}, "https"),
        ({"qb_mode": "sandbox"}, "QB_REDIRECT_URI"),  # still the localhost address
    ],
)
def test_unsafe_public_settings_are_named(settings, changes, expected):
    found = startup_checks.problems(_public(settings, **changes))
    assert len(found) == 1 and expected in found[0]


def test_production_checks_secrets_even_on_a_local_address(settings):
    weak = settings.model_copy(update={"production": True, "admin_password": SecretStr("short")})
    found = startup_checks.problems(weak)
    assert any("ADMIN_PASSWORD" in item for item in found)
    assert not any("https" in item for item in found)


def test_no_secret_value_appears_in_the_messages(settings):
    weak = _public(settings, admin_password=SecretStr("hunter2"), secret_key=SecretStr("s3cr3t"))
    text = " ".join(startup_checks.problems(weak))
    assert "hunter2" not in text and "s3cr3t" not in text


def test_the_app_will_not_start_with_unsafe_public_settings(settings):
    app = create_app(_public(settings, admin_password=SecretStr("short")), start_background_jobs=False)
    with pytest.raises(RuntimeError, match="Refusing to start"):
        with TestClient(app):
            pass


def test_the_app_starts_with_good_public_settings(settings):
    app = create_app(_public(settings), start_background_jobs=False)
    with TestClient(app, base_url="https://reviews.example.com") as client:
        response = client.get("/health")
    assert response.status_code == 200
    assert response.headers["strict-transport-security"] == "max-age=31536000"


def test_no_hsts_on_a_local_address(settings):
    with TestClient(create_app(settings, start_background_jobs=False)) as client:
        assert "strict-transport-security" not in client.get("/health").headers


# --- the visitor's address behind a proxy ----------------------------------------


def _wrong_password(client, forwarded):
    return client.post("/login", data={"password": "nope"}, headers={"X-Forwarded-For": forwarded})


def _proxy_client(settings, hops):
    app = create_app(settings.model_copy(update={"trusted_proxy_hops": hops}), start_background_jobs=False)
    return TestClient(app)


def test_behind_a_proxy_each_visitor_is_throttled_separately(settings):
    with _proxy_client(settings, hops=1) as client:
        client.cookies.clear()
        for _ in range(MAX_FAILURES_PER_CLIENT):
            assert _wrong_password(client, "203.0.113.5").status_code == 401
        assert _wrong_password(client, "203.0.113.5").status_code == 429
        assert _wrong_password(client, "198.51.100.7").status_code == 401


def test_a_visitor_cannot_dodge_the_limit_by_faking_the_header(settings):
    """Only the last entry was added by our proxy; anything before it is made up."""
    with _proxy_client(settings, hops=1) as client:
        client.cookies.clear()
        codes = [_wrong_password(client, f"10.0.0.{n}, 203.0.113.5").status_code for n in range(6)]
    assert codes == [401] * MAX_FAILURES_PER_CLIENT + [429]


def test_without_a_proxy_the_header_is_ignored(settings):
    with _proxy_client(settings, hops=0) as client:
        client.cookies.clear()
        codes = [_wrong_password(client, f"10.0.0.{n}").status_code for n in range(6)]
    assert codes == [401] * MAX_FAILURES_PER_CLIENT + [429]


# --- never sending the mail password unencrypted ----------------------------------


class _SmtpWithoutEncryption:
    """Stands in for smtplib.SMTP talking to a server that offers no STARTTLS."""

    logins: list = []

    def __init__(self, host, port, timeout):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def ehlo(self):
        pass

    def has_extn(self, name):
        return False

    def login(self, user, password):
        self.logins.append(user)

    def send_message(self, message):
        pass


@pytest.mark.parametrize("host, allowed", [("smtp.example.com", False), ("127.0.0.1", True)])
def test_the_password_only_goes_unencrypted_to_this_computer(settings, monkeypatch, host, allowed):
    _SmtpWithoutEncryption.logins = []
    monkeypatch.setattr(mailer.smtplib, "SMTP", _SmtpWithoutEncryption)
    smtp = settings.model_copy(
        update={
            "email_mode": "smtp", "smtp_host": host, "smtp_user": "u",
            "smtp_password": SecretStr("p"), "smtp_from": "from@example.com",
        }
    )
    email = mailer.OutgoingEmail("a@example.com", "s", "t", "<p>t</p>", "https://x.example/u/1")

    if allowed:
        mailer.SmtpMailer(smtp).deliver(email)
    else:
        with pytest.raises(mailer.DeliveryError, match="no encryption") as raised:
            mailer.SmtpMailer(smtp).deliver(email)
        assert raised.value.permanent is False
    assert _SmtpWithoutEncryption.logins == (["u"] if allowed else [])
