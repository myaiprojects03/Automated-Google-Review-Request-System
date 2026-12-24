"""A pretend QuickBooks, for the demo and for tests.

`Simulator` holds the controls (create customers and invoices, record
payments). `SimulatedSource` reads the result back in the same shape the real
QuickBooks source uses. IDs carry a "SIM-" prefix so they can never clash with
real QuickBooks IDs if the mode is switched later.
"""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app import clock
from app.models import SimCustomer, SimInvoice, SimPayment
from app.sources.base import InvoiceRecord


def customer_ref(customer_id: int) -> str:
    return f"SIM-C{customer_id}"


def invoice_ref(invoice_id: int) -> str:
    return f"SIM-I{invoice_id}"


def parse_invoice_ref(ref: str) -> int:
    if not ref.startswith("SIM-I") or not ref[5:].isdigit():
        raise ValueError(f"Unknown invoice '{ref}'")
    return int(ref[5:])


def parse_customer_ref(ref: str) -> int:
    if not ref.startswith("SIM-C") or not ref[5:].isdigit():
        raise ValueError(f"Unknown customer '{ref}'")
    return int(ref[5:])


class Simulator:
    """Controls for the fake QuickBooks. The caller commits the session."""

    def __init__(self, session: Session):
        self.session = session

    def _invoice(self, ref: str) -> SimInvoice:
        invoice = self.session.get(SimInvoice, parse_invoice_ref(ref))
        if invoice is None:
            raise ValueError(f"Unknown invoice '{ref}'")
        return invoice

    def create_customer(self, name: str, email: str | None) -> SimCustomer:
        name = name.strip()
        if not name:
            raise ValueError("Customer name is required")
        customer = SimCustomer(name=name[:200], email=(email or "").strip()[:320] or None)
        self.session.add(customer)
        self.session.flush()
        return customer

    def set_customer_email(self, ref: str, email: str | None) -> SimCustomer:
        customer = self.session.get(SimCustomer, parse_customer_ref(ref))
        if customer is None:
            raise ValueError(f"Unknown customer '{ref}'")
        customer.email = (email or "").strip()[:320] or None
        # Customers do not carry their own change time, so touch their invoices.
        for invoice in self.session.scalars(
            select(SimInvoice).where(SimInvoice.customer_id == customer.id)
        ):
            invoice.updated_at = clock.now()
        self.session.flush()
        return customer

    def create_invoice(self, customer_ref_: str, amount_cents: int) -> SimInvoice:
        if amount_cents <= 0:
            raise ValueError("Invoice amount must be more than zero")
        customer = self.session.get(SimCustomer, parse_customer_ref(customer_ref_))
        if customer is None:
            raise ValueError(f"Unknown customer '{customer_ref_}'")
        invoice = SimInvoice(
            customer_id=customer.id,
            total_cents=amount_cents,
            balance_cents=amount_cents,
            updated_at=clock.now(),
        )
        self.session.add(invoice)
        self.session.flush()
        return invoice

    def pay_invoice(self, ref: str, amount_cents: int | None = None) -> SimInvoice:
        """Record a payment. Without an amount, the whole balance is paid."""
        invoice = self._invoice(ref)
        if invoice.voided:
            raise ValueError("A voided invoice cannot be paid")
        if invoice.balance_cents <= 0:
            raise ValueError("This invoice is already fully paid")
        amount = invoice.balance_cents if amount_cents is None else amount_cents
        if amount <= 0:
            raise ValueError("Payment must be more than zero")
        if amount > invoice.balance_cents:
            raise ValueError("Payment is more than the amount still owed")
        now = clock.now()
        invoice.balance_cents -= amount
        invoice.updated_at = now
        self.session.add(SimPayment(invoice_id=invoice.id, amount_cents=amount, paid_at=now))
        self.session.flush()
        return invoice

    def touch_invoice(self, ref: str) -> SimInvoice:
        """Mark an invoice as changed again, like a re-delivered payment event."""
        invoice = self._invoice(ref)
        invoice.updated_at = clock.now()
        self.session.flush()
        return invoice

    def void_invoice(self, ref: str) -> SimInvoice:
        """Void an invoice: its balance becomes zero but nobody paid anything."""
        invoice = self._invoice(ref)
        invoice.voided = True
        invoice.total_cents = 0
        invoice.balance_cents = 0
        invoice.updated_at = clock.now()
        self.session.flush()
        return invoice


class SimulatedSource:
    name = "simulated"

    def __init__(self, session_factory: sessionmaker[Session]):
        self._session_factory = session_factory

    def list_changed_invoices(self, since: datetime | None) -> list[InvoiceRecord]:
        with self._session_factory() as session:
            query = select(SimInvoice).order_by(SimInvoice.id)
            if since is not None:
                query = query.where(SimInvoice.updated_at > since)
            records = []
            for invoice in session.scalars(query):
                customer = session.get(SimCustomer, invoice.customer_id)
                payments = session.scalars(
                    select(SimPayment).where(SimPayment.invoice_id == invoice.id)
                ).all()
                records.append(
                    InvoiceRecord(
                        invoice_id=invoice_ref(invoice.id),
                        customer_id=customer_ref(customer.id),
                        customer_name=customer.name,
                        customer_email=customer.email,
                        total=Decimal(invoice.total_cents) / 100,
                        balance=Decimal(invoice.balance_cents) / 100,
                        payment_dates=tuple(p.paid_at for p in payments),
                        last_updated=invoice.updated_at,
                        voided=invoice.voided,
                    )
                )
            return records
