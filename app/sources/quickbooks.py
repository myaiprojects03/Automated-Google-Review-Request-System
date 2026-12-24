"""Real QuickBooks Online connection (sandbox company only).

QuickBooksAuth  handles sign-in with Intuit and keeps the tokens fresh.
QuickBooksSource reads invoices, payments and customers and turns them into
                 InvoiceRecord objects.

Endpoints and limits were checked against Intuit's developer documentation.
"""

import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlencode

import httpx
from sqlalchemy.orm import Session, sessionmaker

from app import secretbox
from app.config import Settings
from app.models import QBConnection
from app.sources.base import InvoiceRecord, SourceError, SourceNotReady

logger = logging.getLogger(__name__)

AUTH_URL = "https://appcenter.intuit.com/connect/oauth2"
TOKEN_URL = "https://oauth.platform.intuit.com/oauth2/v1/tokens/bearer"
API_BASE = "https://sandbox-quickbooks.api.intuit.com/v3/company"
SCOPE = "com.intuit.quickbooks.accounting"
MINOR_VERSION = 75
PAGE_SIZE = 1000  # Intuit's maximum per query
ID_CHUNK = 30  # ids per "IN (...)" query, to keep the URL short
STATE_MAX_AGE_SECONDS = 600
REFRESH_MARGIN = timedelta(seconds=120)
MAX_ATTEMPTS = 3

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def _real_now() -> datetime:
    """Token lifetimes are set by Intuit, so they use real time, not the demo clock."""
    return datetime.now(timezone.utc)


def _fault_message(response: httpx.Response) -> str:
    """A short, safe description of an Intuit error response (never the tokens)."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:200]
    if isinstance(body, dict):
        if "error_description" in body:
            return str(body["error_description"])[:200]
        if "error" in body:
            return str(body["error"])[:200]
        errors = (body.get("Fault") or {}).get("Error") or []
        if errors:
            first = errors[0]
            return f"{first.get('Message', '')} {first.get('Detail', '')}".strip()[:200]
    return "unknown error"


class QuickBooksAuth:
    def __init__(
        self,
        settings: Settings,
        session_factory: sessionmaker[Session],
        http: httpx.Client | None = None,
    ):
        self._settings = settings
        self._session_factory = session_factory
        self._http = http or httpx.Client(timeout=20)
        # Intuit replaces the refresh token on every use, so two threads
        # refreshing at once would break the connection. One at a time.
        self._lock = threading.Lock()

    # --- sign-in -------------------------------------------------------------

    @property
    def configured(self) -> bool:
        return bool(self._settings.qb_client_id and self._settings.qb_client_secret.get_secret_value())

    def make_state(self) -> str:
        """A signed, short-lived value that proves the callback belongs to us."""
        key = self._settings.secret_key.get_secret_value()
        if not key:
            raise SourceError("SECRET_KEY is empty; set it in .env before connecting")
        payload = f"{secrets.token_urlsafe(16)}.{int(time.time())}"
        return f"{payload}.{self._sign(key, payload)}"

    def verify_state(self, state: str | None) -> bool:
        key = self._settings.secret_key.get_secret_value()
        if not key or not state:
            return False
        parts = state.split(".")
        if len(parts) != 3 or not parts[1].isdigit():
            return False
        payload = f"{parts[0]}.{parts[1]}"
        if not hmac.compare_digest(self._sign(key, payload), parts[2]):
            return False
        return 0 <= time.time() - int(parts[1]) <= STATE_MAX_AGE_SECONDS

    @staticmethod
    def _sign(key: str, payload: str) -> str:
        return hmac.new(key.encode(), payload.encode(), hashlib.sha256).hexdigest()

    def authorization_url(self, state: str) -> str:
        query = urlencode(
            {
                "client_id": self._settings.qb_client_id,
                "scope": SCOPE,
                "redirect_uri": self._settings.qb_redirect_uri,
                "response_type": "code",
                "state": state,
            }
        )
        return f"{AUTH_URL}?{query}"

    def exchange_code(self, code: str, realm_id: str) -> None:
        """Trade the one-time code from the sign-in for access and refresh tokens."""
        if not _SAFE_ID.match(realm_id or ""):
            raise SourceError("The sign-in response had an invalid company ID")
        payload = self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self._settings.qb_redirect_uri,
            }
        )
        self._save_tokens(realm_id, payload, old_refresh_token=None)
        logger.info("Connected to QuickBooks company %s", realm_id)

    # --- tokens --------------------------------------------------------------

    def get_valid_access_token(self, force_refresh: bool = False) -> tuple[str, str]:
        """Return (access_token, realm_id), refreshing the token first if needed."""
        with self._lock:
            with self._session_factory() as session:
                connection = session.get(QBConnection, 1)
                if connection is None:
                    raise SourceNotReady("QuickBooks is not connected. Open /qb/connect to sign in.")
                now = _real_now()
                if connection.refresh_expires_at <= now:
                    session.delete(connection)
                    session.commit()
                    raise SourceNotReady("The QuickBooks connection expired. Open /qb/connect to sign in again.")
                if not force_refresh and connection.access_expires_at - REFRESH_MARGIN > now:
                    return self._open(connection.access_token), connection.realm_id

                realm_id, old_refresh = connection.realm_id, self._open(connection.refresh_token)

            try:
                payload = self._token_request(
                    {"grant_type": "refresh_token", "refresh_token": old_refresh}
                )
            except _InvalidGrant:
                with self._session_factory() as session:
                    stale = session.get(QBConnection, 1)
                    if stale is not None:
                        session.delete(stale)
                        session.commit()
                raise SourceNotReady(
                    "QuickBooks no longer accepts the saved sign-in. Open /qb/connect to sign in again."
                )
            self._save_tokens(realm_id, payload, old_refresh_token=old_refresh)
            with self._session_factory() as session:
                connection = session.get(QBConnection, 1)
                return self._open(connection.access_token), connection.realm_id

    # --- tokens at rest ------------------------------------------------------

    def _seal(self, token: str) -> str:
        return secretbox.seal(self._settings.secret_key.get_secret_value(), token)

    def _open(self, stored: str) -> str:
        try:
            return secretbox.unseal(self._settings.secret_key.get_secret_value(), stored)
        except secretbox.Unreadable as exc:
            raise SourceNotReady(
                f"The saved QuickBooks sign-in cannot be read ({exc}). Open /qb/connect to sign in again."
            ) from exc

    def protect_stored_tokens(self) -> bool:
        """Encrypt tokens saved by an earlier version as plain text. True if any were."""
        if not self._settings.secret_key.get_secret_value():
            return False
        with self._lock, self._session_factory() as session:
            connection = session.get(QBConnection, 1)
            if connection is None:
                return False
            changed = False
            for field in ("access_token", "refresh_token"):
                stored = getattr(connection, field)
                if not secretbox.is_sealed(stored):
                    setattr(connection, field, self._seal(stored))
                    changed = True
            session.commit()
        if changed:
            logger.info("Encrypted the saved QuickBooks tokens")
        return changed

    def status(self) -> dict:
        with self._session_factory() as session:
            connection = session.get(QBConnection, 1)
            if connection is None:
                return {"connected": False}
            return {
                "connected": True,
                "realm_id": connection.realm_id,
                "connected_at": connection.connected_at.isoformat(),
                "access_token_expires_at": connection.access_expires_at.isoformat(),
                "sign_in_expires_at": connection.refresh_expires_at.isoformat(),
            }

    def disconnect(self) -> None:
        """Forget the saved tokens on this side (the app stays listed in Intuit)."""
        with self._session_factory() as session:
            connection = session.get(QBConnection, 1)
            if connection is not None:
                session.delete(connection)
                session.commit()

    def _token_request(self, data: dict) -> dict:
        if not self.configured:
            raise SourceNotReady("QB_CLIENT_ID and QB_CLIENT_SECRET are not set in .env")
        # Checked before calling Intuit: a new refresh token that cannot be saved is lost.
        if not self._settings.secret_key.get_secret_value():
            raise SourceNotReady("SECRET_KEY is empty, so the sign-in could not be saved")
        try:
            response = self._http.post(
                TOKEN_URL,
                data=data,
                headers={"Accept": "application/json"},
                auth=httpx.BasicAuth(
                    self._settings.qb_client_id,
                    self._settings.qb_client_secret.get_secret_value(),
                ),
            )
        except httpx.HTTPError as exc:
            raise SourceError(f"Could not reach Intuit ({exc.__class__.__name__})") from exc
        if response.status_code == 200:
            return response.json()
        message = _fault_message(response)
        if response.status_code in (400, 401) and "invalid_grant" in message:
            raise _InvalidGrant(message)
        raise SourceError(f"Intuit refused the sign-in request ({response.status_code}: {message})")

    def _save_tokens(self, realm_id: str, payload: dict, old_refresh_token: str | None) -> None:
        now = _real_now()
        with self._session_factory() as session:
            connection = session.get(QBConnection, 1)
            if connection is None:
                connection = QBConnection(id=1, connected_at=now)
                session.add(connection)
            connection.realm_id = realm_id
            connection.access_token = self._seal(payload["access_token"])
            # Always keep the newest refresh token; fall back to the old one if
            # Intuit did not send a new one.
            connection.refresh_token = self._seal(payload.get("refresh_token") or old_refresh_token)
            connection.access_expires_at = now + timedelta(seconds=int(payload.get("expires_in", 3600)))
            connection.refresh_expires_at = now + timedelta(
                seconds=int(payload.get("x_refresh_token_expires_in", 8726400))
            )
            connection.updated_at = now
            session.commit()


class _InvalidGrant(Exception):
    """Intuit says the refresh token is no longer valid."""


class QuickBooksSource:
    name = "quickbooks"

    def __init__(
        self,
        auth: QuickBooksAuth,
        http: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self._auth = auth
        self._http = http or httpx.Client(timeout=30)
        self._sleep = sleep

    # --- reading -------------------------------------------------------------

    def list_changed_invoices(self, since: datetime | None) -> list[InvoiceRecord]:
        where = ""
        if since is not None:
            stamp = since.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            where = f" WHERE MetaData.LastUpdatedTime > '{stamp}'"
        invoices = self._query_all("Invoice", where)
        if not invoices:
            return []

        customer_ids = {i["CustomerRef"]["value"] for i in invoices if i.get("CustomerRef")}
        customers = {c["Id"]: c for c in self._query_by_ids("Customer", customer_ids)}

        # Payment dates are only needed for invoices that are fully settled.
        payment_ids: set[str] = set()
        for invoice in invoices:
            if _is_settled(invoice):
                payment_ids.update(_linked_payment_ids(invoice))
        payments = {p["Id"]: p for p in self._query_by_ids("Payment", payment_ids)}

        records = []
        for invoice in invoices:
            record = to_record(invoice, customers, payments)
            if record is not None:
                records.append(record)
        return records

    def _query_all(self, entity: str, where: str) -> list[dict]:
        rows: list[dict] = []
        position = 1
        while True:
            query = f"SELECT * FROM {entity}{where} STARTPOSITION {position} MAXRESULTS {PAGE_SIZE}"
            page = self._request(query).get("QueryResponse", {}).get(entity, [])
            rows.extend(page)
            if len(page) < PAGE_SIZE:
                return rows
            position += PAGE_SIZE

    def _query_by_ids(self, entity: str, ids: set[str]) -> list[dict]:
        safe = sorted(i for i in ids if _SAFE_ID.match(i))
        rows: list[dict] = []
        for start in range(0, len(safe), ID_CHUNK):
            chunk = safe[start : start + ID_CHUNK]
            quoted = ", ".join(f"'{i}'" for i in chunk)
            query = f"SELECT * FROM {entity} WHERE Id IN ({quoted})"
            rows.extend(self._request(query).get("QueryResponse", {}).get(entity, []))
        return rows

    def _request(self, query: str) -> dict:
        refreshed = False  # have we already forced a token refresh for this request?
        force_refresh = False
        last_problem = "unknown problem"
        for attempt in range(1, MAX_ATTEMPTS + 1):
            token, realm_id = self._auth.get_valid_access_token(force_refresh=force_refresh)
            force_refresh = False
            if not _SAFE_ID.match(realm_id):
                raise SourceError("Saved QuickBooks company ID is invalid")
            try:
                response = self._http.get(
                    f"{API_BASE}/{realm_id}/query",
                    params={"query": query, "minorversion": MINOR_VERSION},
                    headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                )
            except httpx.HTTPError as exc:
                last_problem = f"network error ({exc.__class__.__name__})"
            else:
                status = response.status_code
                if status == 200:
                    body = response.json()
                    if "Fault" in body:
                        raise SourceError(f"QuickBooks query failed: {_fault_message(response)}")
                    return body
                if status == 401 and not refreshed:
                    refreshed = force_refresh = True  # token may have been revoked early: refresh once, retry
                    last_problem = "access token was rejected"
                    continue
                if status in (429, 500, 502, 503, 504):
                    last_problem = f"QuickBooks was busy or unavailable ({status})"
                else:
                    raise SourceError(f"QuickBooks returned {status}: {_fault_message(response)}")
            if attempt < MAX_ATTEMPTS:
                self._sleep(2 ** (attempt - 1))
        raise SourceError(f"QuickBooks request failed after {MAX_ATTEMPTS} attempts: {last_problem}")


# --- turning QuickBooks JSON into InvoiceRecord ------------------------------


def _is_settled(invoice: dict) -> bool:
    return Decimal(str(invoice.get("TotalAmt", 0))) > 0 and Decimal(str(invoice.get("Balance", 0))) <= 0


def _linked_payment_ids(invoice: dict) -> list[str]:
    return [
        link["TxnId"]
        for link in invoice.get("LinkedTxn", [])
        if link.get("TxnType") == "Payment" and link.get("TxnId")
    ]


def _first_email(value: str | None) -> str | None:
    """QuickBooks can hold several addresses in one field; use the first."""
    if not value:
        return None
    first = re.split(r"[,;]", value)[0].strip()
    return first or None


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _parse_date(value: str) -> datetime:
    """QuickBooks transaction dates are plain dates; treat them as midnight UTC."""
    return datetime.fromisoformat(value[:10]).replace(tzinfo=timezone.utc)


def to_record(invoice: dict, customers: dict[str, dict], payments: dict[str, dict]) -> InvoiceRecord | None:
    """Convert one QuickBooks invoice. Returns None if it lacks the basics."""
    ref = invoice.get("CustomerRef") or {}
    customer_id = ref.get("value")
    if not invoice.get("Id") or not customer_id:
        logger.warning("Skipping an invoice without an ID or customer: %s", invoice.get("Id"))
        return None

    customer = customers.get(customer_id, {})
    email = _first_email((invoice.get("BillEmail") or {}).get("Address")) or _first_email(
        (customer.get("PrimaryEmailAddr") or {}).get("Address")
    )
    name = customer.get("DisplayName") or ref.get("name") or f"Customer {customer_id}"

    payment_dates = []
    if _is_settled(invoice):
        for payment_id in _linked_payment_ids(invoice):
            payment = payments.get(payment_id)
            if payment and payment.get("TxnDate"):
                payment_dates.append(_parse_date(payment["TxnDate"]))

    updated = (invoice.get("MetaData") or {}).get("LastUpdatedTime")
    return InvoiceRecord(
        invoice_id=str(invoice["Id"]),
        customer_id=str(customer_id),
        customer_name=name,
        customer_email=email,
        total=Decimal(str(invoice.get("TotalAmt", 0))),
        balance=Decimal(str(invoice.get("Balance", 0))),
        payment_dates=tuple(payment_dates),
        last_updated=_parse_timestamp(updated) if updated else _real_now(),
        # QuickBooks sets the total to zero when an invoice is voided, and
        # fully_paid already rejects a zero total, so no separate check is needed.
        voided=False,
    )
