"""The real QuickBooks client, tested against a fake Intuit server (no network)."""

import base64
import re
import time
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import parse_qsl, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import sessionmaker

from app import secretbox
from app.main import create_app
from app.models import ActivityLog, QBConnection, ReviewRequest
from app.sources import quickbooks
from app.sources.base import SourceError, SourceNotReady
from app.sources.quickbooks import AUTH_URL, QuickBooksAuth, QuickBooksSource, to_record

# --- sample QuickBooks data ---------------------------------------------------


def qb_invoice(
    id="101",
    customer="7",
    total=150.0,
    balance=0,
    payments=("55",),
    email="ali@example.com",
    updated="2026-12-20T10:00:00-08:00",
):
    invoice = {
        "Id": id,
        "CustomerRef": {"value": customer, "name": "Ali Khan"},
        "TotalAmt": total,
        "Balance": balance,
        "MetaData": {"LastUpdatedTime": updated},
        "LinkedTxn": [{"TxnId": p, "TxnType": "Payment"} for p in payments],
    }
    if email:
        invoice["BillEmail"] = {"Address": email}
    return invoice


def qb_payment(id="55", date_="2026-12-20"):
    return {"Id": id, "TxnDate": date_}


def qb_customer(id="7", name="Ali Khan", email="ali.customer@example.com"):
    customer = {"Id": id, "DisplayName": name}
    if email:
        customer["PrimaryEmailAddr"] = {"Address": email}
    return customer


class FakeIntuit:
    """Stands in for both Intuit's sign-in server and the QuickBooks API."""

    def __init__(self):
        self.invoices, self.customers, self.payments = [], [], []
        self.queries: list[str] = []
        self.token_calls: list[dict] = []
        self.api_tokens: list[str] = []
        self.api_failures: list[int] = []  # statuses to return before behaving
        self.refresh_rejected = False

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth.platform.intuit.com":
            return self._token(request)
        return self._api(request)

    def _token(self, request):
        form = dict(parse_qsl(request.content.decode()))
        form["_auth"] = request.headers.get("Authorization", "")
        self.token_calls.append(form)
        if form["grant_type"] == "refresh_token" and self.refresh_rejected:
            return httpx.Response(400, json={"error": "invalid_grant"})
        n = len(self.token_calls)
        return httpx.Response(
            200,
            json={
                "access_token": f"access-{n}",
                "refresh_token": f"refresh-{n}",
                "expires_in": 3600,
                "x_refresh_token_expires_in": 8726400,
            },
        )

    def _api(self, request):
        query = request.url.params["query"]
        self.queries.append(query)
        self.api_tokens.append(request.headers["Authorization"])
        assert request.url.params["minorversion"] == "75"
        if self.api_failures:
            status = self.api_failures.pop(0)
            return httpx.Response(status, json={"Fault": {"Error": [{"Message": "nope"}]}})
        entity = re.search(r"FROM (\w+)", query).group(1)
        rows = {"Invoice": self.invoices, "Customer": self.customers, "Payment": self.payments}[entity]
        in_match = re.search(r"IN \(([^)]*)\)", query)
        if in_match:
            wanted = set(re.findall(r"'([^']+)'", in_match.group(1)))
            rows = [r for r in rows if r["Id"] in wanted]
        start_match = re.search(r"STARTPOSITION (\d+)", query)
        start = int(start_match.group(1)) if start_match else 1
        size_match = re.search(r"MAXRESULTS (\d+)", query)
        size = int(size_match.group(1)) if size_match else 100
        return httpx.Response(200, json={"QueryResponse": {entity: rows[start - 1 : start - 1 + size]}})


@pytest.fixture
def intuit():
    return FakeIntuit()


@pytest.fixture
def qb_settings(settings):
    return settings.model_copy(
        update={
            "qb_mode": "sandbox",
            "qb_client_id": "client-id",
            "qb_client_secret": SecretStr("client-secret"),
            "go_live_date": date(2000, 1, 1),
        }
    )


@pytest.fixture
def factory(engine):
    return sessionmaker(engine, expire_on_commit=False)


@pytest.fixture
def auth(qb_settings, factory, intuit):
    return QuickBooksAuth(qb_settings, factory, http=intuit.client())


@pytest.fixture
def connected(auth):
    auth.exchange_code("the-code", "9130")
    return auth


@pytest.fixture
def source(connected, intuit):
    sleeps: list[float] = []
    src = QuickBooksSource(connected, http=intuit.client(), sleep=sleeps.append)
    src.sleeps = sleeps
    return src


def expire_access_token(factory):
    with factory() as session:
        connection = session.get(QBConnection, 1)
        connection.access_expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        session.commit()


# --- turning QuickBooks data into records -------------------------------------


def test_paid_invoice_becomes_a_record():
    record = to_record(qb_invoice(), {"7": qb_customer()}, {"55": qb_payment()})
    assert record.invoice_id == "101"
    assert record.customer_id == "7"
    assert record.customer_name == "Ali Khan"
    assert record.total == Decimal("150.0")
    assert record.fully_paid is True
    assert record.paid_at == datetime(2026, 12, 20, tzinfo=timezone.utc)
    assert record.last_updated == datetime(2026, 12, 20, 18, 0, tzinfo=timezone.utc)


def test_invoice_email_wins_over_customer_email():
    record = to_record(qb_invoice(), {"7": qb_customer()}, {"55": qb_payment()})
    assert record.customer_email == "ali@example.com"


def test_customer_email_is_the_fallback():
    record = to_record(qb_invoice(email=None), {"7": qb_customer()}, {"55": qb_payment()})
    assert record.customer_email == "ali.customer@example.com"


def test_missing_email_stays_missing():
    record = to_record(qb_invoice(email=None), {"7": qb_customer(email=None)}, {"55": qb_payment()})
    assert record.customer_email is None


def test_first_of_several_emails_is_used():
    record = to_record(qb_invoice(email="a@x.com, b@y.com"), {}, {"55": qb_payment()})
    assert record.customer_email == "a@x.com"


def test_partially_paid_invoice_is_not_fully_paid():
    record = to_record(qb_invoice(total=150.0, balance=50.0), {}, {"55": qb_payment()})
    assert record.fully_paid is False


def test_zero_total_invoice_is_not_fully_paid():
    """A voided QuickBooks invoice has a zero total and a zero balance."""
    assert to_record(qb_invoice(total=0, balance=0), {}, {}).fully_paid is False


def test_zero_balance_without_a_payment_is_not_fully_paid():
    """For example an invoice cleared by a credit memo."""
    record = to_record(qb_invoice(payments=()), {}, {})
    assert record.fully_paid is False


def test_customer_name_falls_back_to_the_invoice_reference():
    assert to_record(qb_invoice(), {}, {"55": qb_payment()}).customer_name == "Ali Khan"


def test_invoice_without_a_customer_is_skipped():
    invoice = qb_invoice()
    del invoice["CustomerRef"]
    assert to_record(invoice, {}, {}) is None


# --- sign-in --------------------------------------------------------------------


def test_authorization_url_asks_for_the_accounting_scope(auth, qb_settings):
    url = urlparse(auth.authorization_url("abc"))
    query = dict(parse_qsl(url.query))
    assert f"{url.scheme}://{url.netloc}{url.path}" == AUTH_URL
    assert query["scope"] == "com.intuit.quickbooks.accounting"
    assert query["client_id"] == "client-id"
    assert query["redirect_uri"] == qb_settings.qb_redirect_uri
    assert query["response_type"] == "code"
    assert query["state"] == "abc"


def test_state_round_trip(auth):
    assert auth.verify_state(auth.make_state()) is True


def test_tampered_state_is_rejected(auth):
    nonce, ts, sig = auth.make_state().split(".")
    assert auth.verify_state(f"{nonce}.{ts}.{'0' * len(sig)}") is False
    assert auth.verify_state(f"other.{ts}.{sig}") is False
    assert auth.verify_state("garbage") is False
    assert auth.verify_state(None) is False


def test_old_state_is_rejected(auth, monkeypatch):
    state = auth.make_state()
    real = time.time()
    monkeypatch.setattr(quickbooks.time, "time", lambda: real + 3600)
    assert auth.verify_state(state) is False


def test_exchange_code_saves_tokens_and_sends_the_client_credentials(connected, intuit, factory):
    [call] = intuit.token_calls
    assert call["grant_type"] == "authorization_code"
    assert call["code"] == "the-code"
    sent = base64.b64decode(call["_auth"].removeprefix("Basic ")).decode()
    assert sent == "client-id:client-secret"

    with factory() as session:
        connection = session.get(QBConnection, 1)
    assert connection.realm_id == "9130"
    assert secretbox.unseal("test-secret-key", connection.access_token) == "access-1"
    assert secretbox.unseal("test-secret-key", connection.refresh_token) == "refresh-1"
    assert connection.refresh_expires_at > datetime.now(timezone.utc) + timedelta(days=100)


def test_invalid_company_id_is_refused(auth):
    with pytest.raises(SourceError):
        auth.exchange_code("code", "1; DROP TABLE")


def test_status_never_shows_tokens(connected):
    status = connected.status()
    assert status["connected"] is True and status["realm_id"] == "9130"
    assert "access-1" not in str(status) and "refresh-1" not in str(status)


def test_not_connected_is_reported_as_not_ready(auth):
    assert auth.status() == {"connected": False}
    with pytest.raises(SourceNotReady, match="not connected"):
        auth.get_valid_access_token()


def test_missing_keys_are_reported_as_not_ready(settings, factory, intuit):
    blank = settings.model_copy(update={"qb_mode": "sandbox"})
    with pytest.raises(SourceNotReady, match="QB_CLIENT_ID"):
        QuickBooksAuth(blank, factory, http=intuit.client()).exchange_code("c", "1")


# --- keeping the tokens fresh -----------------------------------------------


def test_valid_token_is_reused_without_calling_intuit(connected, intuit):
    assert connected.get_valid_access_token() == ("access-1", "9130")
    assert len(intuit.token_calls) == 1


def test_expired_token_is_refreshed_and_the_new_refresh_token_is_kept(connected, intuit, factory):
    expire_access_token(factory)
    token, realm = connected.get_valid_access_token()
    assert (token, realm) == ("access-2", "9130")
    assert intuit.token_calls[1]["grant_type"] == "refresh_token"
    assert intuit.token_calls[1]["refresh_token"] == "refresh-1"
    with factory() as session:
        stored = session.get(QBConnection, 1).refresh_token
    assert secretbox.unseal("test-secret-key", stored) == "refresh-2"  # Intuit replaces it


def test_token_about_to_expire_is_refreshed_early(connected, intuit, factory):
    with factory() as session:
        session.get(QBConnection, 1).access_expires_at = datetime.now(timezone.utc) + timedelta(seconds=30)
        session.commit()
    assert connected.get_valid_access_token()[0] == "access-2"


def test_rejected_refresh_token_means_sign_in_again(connected, intuit, factory):
    expire_access_token(factory)
    intuit.refresh_rejected = True
    with pytest.raises(SourceNotReady, match="sign in again"):
        connected.get_valid_access_token()
    assert connected.status() == {"connected": False}


def test_expired_sign_in_means_sign_in_again(connected, factory):
    with factory() as session:
        session.get(QBConnection, 1).refresh_expires_at = datetime.now(timezone.utc) - timedelta(days=1)
        session.commit()
    with pytest.raises(SourceNotReady, match="expired"):
        connected.get_valid_access_token()
    assert connected.status() == {"connected": False}


def test_disconnect_forgets_the_tokens(connected):
    connected.disconnect()
    assert connected.status() == {"connected": False}


# --- reading invoices ---------------------------------------------------------


def test_reads_a_paid_invoice_with_customer_and_payment(source, intuit):
    intuit.invoices = [qb_invoice()]
    intuit.customers = [qb_customer()]
    intuit.payments = [qb_payment()]
    [record] = source.list_changed_invoices(None)
    assert record.fully_paid and record.invoice_id == "101"
    assert record.customer_email == "ali@example.com"


def test_only_asks_for_changes_since_the_marker(source, intuit):
    source.list_changed_invoices(datetime(2026, 12, 1, 9, 30, 5, tzinfo=timezone.utc))
    assert "MetaData.LastUpdatedTime > '2026-12-01T09:30:05Z'" in intuit.queries[0]
    intuit.queries.clear()
    source.list_changed_invoices(None)
    assert "WHERE" not in intuit.queries[0]


def test_payments_are_only_fetched_for_settled_invoices(source, intuit):
    intuit.invoices = [
        qb_invoice(id="1", payments=("55",)),
        qb_invoice(id="2", total=100, balance=40, payments=("56",)),
    ]
    intuit.payments = [qb_payment("55"), qb_payment("56")]
    source.list_changed_invoices(None)
    payment_queries = [q for q in intuit.queries if "FROM Payment" in q]
    assert len(payment_queries) == 1
    assert "'55'" in payment_queries[0] and "'56'" not in payment_queries[0]


def test_no_changes_means_no_extra_requests(source, intuit):
    assert source.list_changed_invoices(None) == []
    assert len(intuit.queries) == 1


def test_pages_are_followed(source, intuit, monkeypatch):
    monkeypatch.setattr(quickbooks, "PAGE_SIZE", 2)
    intuit.invoices = [qb_invoice(id=str(n), payments=()) for n in range(1, 6)]
    records = source.list_changed_invoices(None)
    assert [r.invoice_id for r in records] == ["1", "2", "3", "4", "5"]


def test_busy_quickbooks_is_retried_with_a_pause(source, intuit):
    intuit.api_failures = [503, 429]
    intuit.invoices = [qb_invoice()]
    intuit.customers, intuit.payments = [qb_customer()], [qb_payment()]
    assert len(source.list_changed_invoices(None)) == 1
    assert source.sleeps == [1, 2]


def test_gives_up_after_three_attempts(source, intuit):
    intuit.api_failures = [503, 503, 503]
    with pytest.raises(SourceError, match="after 3 attempts"):
        source.list_changed_invoices(None)


def test_rejected_token_is_refreshed_once_then_retried(source, intuit):
    intuit.api_failures = [401]
    intuit.invoices = [qb_invoice(payments=())]
    assert len(source.list_changed_invoices(None)) == 1
    assert intuit.api_tokens[0] == "Bearer access-1"
    assert intuit.api_tokens[1] == "Bearer access-2"  # a fresh token on the retry


def test_a_token_that_stays_rejected_is_not_retried_forever(source, intuit):
    intuit.api_failures = [401, 401, 401]
    with pytest.raises(SourceError):
        source.list_changed_invoices(None)
    assert len(intuit.queries) <= 3


def test_other_errors_are_not_retried(source, intuit):
    intuit.api_failures = [400]
    with pytest.raises(SourceError, match="400"):
        source.list_changed_invoices(None)
    assert len(intuit.queries) == 1
    assert source.sleeps == []


def test_network_problems_are_retried_then_reported(connected):
    def broken(request):
        raise httpx.ConnectError("down")

    sleeps = []
    src = QuickBooksSource(connected, http=httpx.Client(transport=httpx.MockTransport(broken)), sleep=sleeps.append)
    with pytest.raises(SourceError, match="network error"):
        src.list_changed_invoices(None)
    assert len(sleeps) == 2


def test_unsafe_ids_from_the_api_are_never_put_into_a_query(source, intuit):
    intuit.invoices = [qb_invoice(customer="7' OR '1'='1", payments=())]
    source.list_changed_invoices(None)
    assert not any("OR '1'" in q for q in intuit.queries)


def test_not_connected_source_is_not_ready(auth, intuit):
    with pytest.raises(SourceNotReady):
        QuickBooksSource(auth, http=intuit.client()).list_changed_invoices(None)


# --- the whole flow through the app -------------------------------------------


@pytest.fixture
def client(qb_settings, intuit):
    app = create_app(qb_settings, start_background_jobs=False, http_client=intuit.client())
    with TestClient(app, follow_redirects=False) as client:
        yield client


def sign_in(client, qb_settings):
    location = client.get("/qb/connect").headers["location"]
    state = dict(parse_qsl(urlparse(location).query))["state"]
    callback = urlparse(qb_settings.qb_redirect_uri).path
    return client.get(callback, params={"code": "abc", "state": state, "realmId": "9130"})


def test_connect_sends_the_browser_to_intuit(client):
    response = client.get("/qb/connect")
    assert response.status_code in (302, 307)
    assert response.headers["location"].startswith(AUTH_URL)


def test_connect_without_keys_explains_what_is_missing(settings, intuit):
    no_keys = settings.model_copy(update={"qb_mode": "sandbox"})
    app = create_app(no_keys, start_background_jobs=False, http_client=intuit.client())
    with TestClient(app, follow_redirects=False) as client:
        response = client.get("/qb/connect")
    assert response.status_code == 400 and "QB_CLIENT_ID" in response.text


def test_callback_connects_and_status_shows_it(client, qb_settings):
    assert client.get("/qb/status").json()["connected"] is False
    response = sign_in(client, qb_settings)
    assert response.status_code == 303
    status = client.get("/qb/status").json()
    assert status["connected"] is True and status["realm_id"] == "9130"


def test_callback_with_a_forged_state_is_rejected(client, qb_settings):
    callback = urlparse(qb_settings.qb_redirect_uri).path
    response = client.get(callback, params={"code": "abc", "state": "forged", "realmId": "9130"})
    assert response.status_code == 400
    assert client.get("/qb/status").json()["connected"] is False


def test_callback_reports_a_cancelled_sign_in(client, qb_settings):
    callback = urlparse(qb_settings.qb_redirect_uri).path
    response = client.get(callback, params={"error": "access_denied"})
    assert response.status_code == 400 and "access_denied" in response.text


def test_callback_output_is_escaped(client, qb_settings):
    callback = urlparse(qb_settings.qb_redirect_uri).path
    response = client.get(callback, params={"error": "<script>alert(1)</script>"})
    assert "<script>" not in response.text


def test_sync_before_connecting_is_a_clear_warning(client, factory):
    result = client.post("/sync/run").json()
    assert result["status"] == "not_ready" and "not connected" in result["message"]


def test_paid_quickbooks_invoice_becomes_a_review_request(client, qb_settings, intuit, factory):
    sign_in(client, qb_settings)
    intuit.invoices = [
        qb_invoice(id="101"),
        qb_invoice(id="102", total=200, balance=80, payments=("56",)),
    ]
    intuit.customers, intuit.payments = [qb_customer()], [qb_payment("55"), qb_payment("56")]

    result = client.post("/sync/run").json()
    assert (result["status"], result["new_requests"], result["not_fully_paid"]) == ("ok", 1, 1)

    again = client.post("/sync/run").json()
    assert again["new_requests"] == 0  # the same invoice is not queued twice

    with factory() as session:
        [request] = session.scalars(select(ReviewRequest)).all()
        assert request.invoice_id == "101"
        assert session.scalar(select(ActivityLog).where(ActivityLog.event == "invoice_paid"))

    status = client.get("/sync/status").json()
    assert status["source"] == "quickbooks"
    assert status["review_requests"] == {"pending": 1}


def test_simulator_controls_are_not_available_in_sandbox_mode(client):
    assert client.get("/sim/state").status_code == 404
