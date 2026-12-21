"""What every invoice source (simulated or real QuickBooks) must provide.

The rest of the app only knows about InvoiceRecord, so the two sources are
interchangeable.
"""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol


class SourceError(Exception):
    """Something went wrong reading invoices. Safe to retry on the next run."""


class SourceNotReady(SourceError):
    """The source cannot be used yet (for example QuickBooks is not connected)."""


@dataclass(frozen=True)
class InvoiceRecord:
    invoice_id: str
    customer_id: str
    customer_name: str
    customer_email: str | None
    total: Decimal
    balance: Decimal
    # Dates of the payments applied to the invoice. Sources only need to fill
    # this in for invoices whose balance is zero.
    payment_dates: tuple[datetime, ...]
    last_updated: datetime
    voided: bool = False

    @property
    def fully_paid(self) -> bool:
        """True only for an invoice that was really settled by payments.

        A zero balance alone is not enough: a voided invoice also has a zero
        balance, and so does one cleared by a credit instead of a payment.
        """
        return (
            not self.voided
            and self.total > 0
            and self.balance <= 0
            and len(self.payment_dates) > 0
        )

    @property
    def paid_at(self) -> datetime | None:
        return max(self.payment_dates) if self.payment_dates else None


class InvoiceSource(Protocol):
    name: str

    def list_changed_invoices(self, since: datetime | None) -> list[InvoiceRecord]:
        """Invoices created or changed after `since` (all of them if None)."""
        ...
