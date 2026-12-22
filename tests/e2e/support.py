"""Helpers for the end-to-end tests.

`World` is a person running the whole system. Everything is done the way an
admin would do it: through the dashboard's own forms and buttons, with the same
background job (`_cycle_job`) the scheduler runs. Only the outside world is
replaced: the pretend QuickBooks is the project's simulator, and the mail
server is either a recording `Inbox` or a real local SMTP server.

Time is the demo clock, so "six months later" takes no waiting.
"""

import html
import re
from dataclasses import dataclass
from datetime import datetime, timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import clock
from app.main import create_app
from app.models import (
    ActivityLog,
    Customer,
    EmailLog,
    ReviewRequest,
    SimCustomer,
    SimInvoice,
)
from app.scheduler import _cycle_job
from app.sources.base import SourceError


class Inbox:
    """A mail server that keeps what it was given. `plan` scripts failures, one per attempt:
    None = deliver it, or an exception to raise (see app.mailer.DeliveryError)."""

    mode = "outbox"

    def __init__(self):
        self.sent = []
        self.attempts = 0
        self.plan: list = []

    def deliver(self, email):
        self.attempts += 1
        outcome = self.plan.pop(0) if self.plan else None
        if outcome is not None:
            raise outcome
        self.sent.append(email)

    def to(self, address):
        return [m for m in self.sent if m.to == address]


class FlakySource:
    """Wraps the simulator and can fail on demand, like QuickBooks having a bad day."""

    def __init__(self, inner):
        self.inner = inner
        self.name = inner.name
        self.failure: Exception | None = None
        self.deliver_twice = False
        self.calls = 0

    def list_changed_invoices(self, since):
        self.calls += 1
        if self.failure:
            raise self.failure
        records = self.inner.list_changed_invoices(since)
        return records + records if self.deliver_twice else records


@dataclass
class Flash:
    kind: str
    text: str


class World:
    def __init__(self, settings, mailer=None, start_background_jobs=False):
        self.settings = settings
        self.inbox = mailer
        self._closed = False
        self.client = TestClient(create_app(settings, start_background_jobs=start_background_jobs))
        self.client.__enter__()  # starts the app and logs in as admin
        self.app = self.client.app
        self.factory = self.app.state.session_factory
        self.source = FlakySource(self.app.state.source)
        self.app.state.source = self.source
        self.flash: Flash | None = None

    def close(self) -> None:
        if not self._closed:  # safe to call twice: restart tests close it themselves
            self._closed = True
            self.client.__exit__(None, None, None)

    # --- acting like the admin -----------------------------------------------------

    def page(self, path: str) -> str:
        response = self.client.get(path)
        assert response.status_code == 200, f"{path} answered {response.status_code}"
        return response.text

    def _csrf(self) -> str:
        return re.search(r'name="csrf_token" value="([0-9a-f]+)"', self.page("/dashboard/tools")).group(1)

    def act(self, path: str, **data) -> Flash | None:
        """Press a button. Follows the redirect and remembers the message the page showed."""
        response = self.client.post(path, data={"csrf_token": self._csrf(), **data})
        assert response.status_code == 200, f"{path} answered {response.status_code}: {response.text[:200]}"
        found = re.search(r'<div class="flash (ok|error)" role="status">(.*?)</div>', response.text, re.S)
        self.flash = Flash(found.group(1), html.unescape(re.sub(r"<[^>]+>", "", found.group(2))).strip()) if found else None
        return self.flash

    def customer(self, name: str, email: str | None = "") -> str:
        self.act("/dashboard/tools/sim/customer", name=name, email=email or "")
        with self.factory() as session:
            return f"SIM-C{session.scalar(select(SimCustomer.id).order_by(SimCustomer.id.desc()))}"

    def invoice(self, customer_ref: str, amount: str = "150.00") -> str:
        self.act("/dashboard/tools/sim/invoice", customer_id=customer_ref, amount=amount)
        assert self.flash.kind == "ok", self.flash.text
        with self.factory() as session:
            return f"SIM-I{session.scalar(select(SimInvoice.id).order_by(SimInvoice.id.desc()))}"

    def pay(self, invoice_ref: str, amount: str = "") -> Flash:
        return self.act("/dashboard/tools/sim/pay", invoice_id=invoice_ref, amount=amount)

    def paid_invoice(self, customer_ref: str, amount: str = "150.00") -> str:
        ref = self.invoice(customer_ref, amount)
        self.pay(ref)
        return ref

    def replay(self, invoice_ref: str) -> Flash:
        return self.act("/dashboard/tools/sim/touch", invoice_id=invoice_ref)

    def void(self, invoice_ref: str) -> Flash:
        return self.act("/dashboard/tools/sim/void", invoice_id=invoice_ref)

    def set_email(self, customer_ref: str, email: str) -> Flash:
        return self.act("/dashboard/tools/sim/customer-email", customer_id=customer_ref, email=email)

    def check(self) -> Flash:
        """The 'Check for paid invoices now' button."""
        return self.act("/dashboard/tools/sync")

    def send(self) -> Flash:
        """The 'Send due emails now' button."""
        return self.act("/dashboard/tools/emails")

    def cycle(self) -> None:
        """What the scheduler does every few minutes: look for paid invoices, then send emails."""
        _cycle_job(self.app)

    def review_received(self, invoice_ref: str, on: str = "") -> Flash:
        return self.act(f"/dashboard/requests/{self.req(invoice_ref).id}/review-received", received_on=on)

    def retry(self, invoice_ref: str) -> Flash:
        return self.act(f"/dashboard/requests/{self.req(invoice_ref).id}/retry")

    # --- time ------------------------------------------------------------------------

    def now(self) -> datetime:
        return clock.now()

    def advance(self, days: int = 0, hours: int = 0, minutes: int = 0) -> None:
        """Move the demo clock forward. Whole days use the dashboard button; others set it directly."""
        if days and not hours and not minutes:
            self.act("/dashboard/tools/sim/clock-advance", days=str(days))
            assert self.flash.kind == "ok", self.flash.text
        else:
            clock.advance(timedelta(days=days, hours=hours, minutes=minutes))

    def advance_to(self, moment: datetime) -> None:
        assert moment >= self.now(), "the clock only moves forward"
        clock.advance(moment - self.now())

    # --- looking at the data ------------------------------------------------------------

    def req(self, invoice_ref: str) -> ReviewRequest:
        with self.factory() as session:
            request = session.scalar(select(ReviewRequest).where(ReviewRequest.invoice_id == invoice_ref))
            assert request is not None, f"no review request exists for {invoice_ref}"
            request.customer  # load before the session closes
            session.expunge_all()
            return request

    def has_request(self, invoice_ref: str) -> bool:
        with self.factory() as session:
            return session.scalar(select(ReviewRequest.id).where(ReviewRequest.invoice_id == invoice_ref)) is not None

    def requests(self) -> list[ReviewRequest]:
        with self.factory() as session:
            rows = session.scalars(select(ReviewRequest).order_by(ReviewRequest.id)).all()
            for row in rows:
                row.customer
            session.expunge_all()
            return rows

    def customer_row(self, name: str) -> Customer:
        with self.factory() as session:
            row = session.scalar(select(Customer).where(Customer.name == name))
            session.expunge_all()
            return row

    def emails(self, kind: str | None = None, status: str | None = None, invoice_ref: str | None = None) -> list[EmailLog]:
        with self.factory() as session:
            query = select(EmailLog).order_by(EmailLog.id)
            if kind:
                query = query.where(EmailLog.kind == kind)
            if status:
                query = query.where(EmailLog.status == status)
            rows = session.scalars(query).all()
            if invoice_ref:
                wanted = self.req(invoice_ref).id
                rows = [r for r in rows if r.review_request_id == wanted]
            session.expunge_all()
            return rows

    def log(self, event: str | None = None, level: str | None = None) -> list[ActivityLog]:
        with self.factory() as session:
            query = select(ActivityLog).order_by(ActivityLog.id)
            if event:
                query = query.where(ActivityLog.event == event)
            if level:
                query = query.where(ActivityLog.level == level)
            rows = session.scalars(query).all()
            session.expunge_all()
            return rows

    # --- breaking things ------------------------------------------------------------------

    def break_quickbooks(self, message: str = "QuickBooks could not be reached") -> None:
        self.source.failure = SourceError(message)

    def fix_quickbooks(self) -> None:
        self.source.failure = None
