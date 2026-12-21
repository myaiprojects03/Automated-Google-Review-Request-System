"""Controls for the simulated QuickBooks (only used when QB_MODE=simulated).

The dashboard in Phase 5 will put buttons on top of these. Until then they can
be tried from the interactive page at /docs.
"""

from datetime import timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import clock, state
from app.db import get_session
from app.models import SimCustomer, SimInvoice
from app.sources.simulated import Simulator, customer_ref, invoice_ref

router = APIRouter(prefix="/sim", tags=["Simulator"])


class NewCustomer(BaseModel):
    name: str
    email: str | None = Field(default=None, description="Leave empty or type a bad address to test skipping")


class NewEmail(BaseModel):
    email: str | None = None


class NewInvoice(BaseModel):
    customer_id: str = Field(examples=["SIM-C1"])
    amount: Decimal = Field(gt=0, decimal_places=2, description="In dollars, for example 150.00")


class Payment(BaseModel):
    amount: Decimal | None = Field(
        default=None, gt=0, decimal_places=2, description="In dollars. Leave empty to pay the full balance"
    )


class ClockMove(BaseModel):
    days: int = Field(ge=1, le=1000)


def _cents(amount: Decimal) -> int:
    return int((amount * 100).to_integral_value())


def _run(session: Session, action):
    """Run a simulator action, commit, and turn input mistakes into a 400 error."""
    try:
        result = action(Simulator(session))
        session.commit()
        return result
    except ValueError as exc:
        session.rollback()
        raise HTTPException(status_code=400, detail=str(exc))


def _invoice_view(invoice: SimInvoice, customer: SimCustomer) -> dict:
    if invoice.voided:
        status = "voided"
    elif invoice.balance_cents == 0:
        status = "paid"
    elif invoice.balance_cents < invoice.total_cents:
        status = "partially paid"
    else:
        status = "unpaid"
    return {
        "invoice_id": invoice_ref(invoice.id),
        "customer": customer.name,
        "customer_id": customer_ref(customer.id),
        "total": invoice.total_cents / 100,
        "balance": invoice.balance_cents / 100,
        "status": status,
    }


def _clock_view() -> dict:
    return {
        "simulated_now": clock.now().isoformat(),
        "days_ahead": round(clock.get_offset().total_seconds() / 86400, 2),
    }


@router.get("/state")
def sim_state(session: Session = Depends(get_session)):
    customers = session.scalars(select(SimCustomer).order_by(SimCustomer.id)).all()
    by_id = {c.id: c for c in customers}
    invoices = session.scalars(select(SimInvoice).order_by(SimInvoice.id)).all()
    return {
        "clock": _clock_view(),
        "customers": [
            {"customer_id": customer_ref(c.id), "name": c.name, "email": c.email} for c in customers
        ],
        "invoices": [_invoice_view(i, by_id[i.customer_id]) for i in invoices],
    }


@router.post("/customers")
def create_customer(body: NewCustomer, session: Session = Depends(get_session)):
    customer = _run(session, lambda sim: sim.create_customer(body.name, body.email))
    return {"customer_id": customer_ref(customer.id), "name": customer.name, "email": customer.email}


@router.post("/customers/{customer_id}/email")
def set_email(customer_id: str, body: NewEmail, session: Session = Depends(get_session)):
    customer = _run(session, lambda sim: sim.set_customer_email(customer_id, body.email))
    return {"customer_id": customer_ref(customer.id), "email": customer.email}


@router.post("/invoices")
def create_invoice(body: NewInvoice, session: Session = Depends(get_session)):
    invoice = _run(session, lambda sim: sim.create_invoice(body.customer_id, _cents(body.amount)))
    return _invoice_view(invoice, session.get(SimCustomer, invoice.customer_id))


@router.post("/invoices/{invoice_id}/pay")
def pay_invoice(invoice_id: str, body: Payment | None = None, session: Session = Depends(get_session)):
    """Pay in full, or part of it by giving an amount."""
    cents = _cents(body.amount) if body and body.amount is not None else None
    invoice = _run(session, lambda sim: sim.pay_invoice(invoice_id, cents))
    return _invoice_view(invoice, session.get(SimCustomer, invoice.customer_id))


@router.post("/invoices/{invoice_id}/touch")
def touch_invoice(invoice_id: str, session: Session = Depends(get_session)):
    """Pretend the same payment event arrived again (to test duplicate handling)."""
    invoice = _run(session, lambda sim: sim.touch_invoice(invoice_id))
    return _invoice_view(invoice, session.get(SimCustomer, invoice.customer_id))


@router.post("/invoices/{invoice_id}/void")
def void_invoice(invoice_id: str, session: Session = Depends(get_session)):
    """Void an invoice: zero balance, but nobody paid, so no review request."""
    invoice = _run(session, lambda sim: sim.void_invoice(invoice_id))
    return _invoice_view(invoice, session.get(SimCustomer, invoice.customer_id))


@router.post("/clock/advance")
def advance_clock(body: ClockMove, session: Session = Depends(get_session)):
    """Move the app's clock forward, to see a reminder or the six-month rule kick in."""
    clock.advance(timedelta(days=body.days))
    state.save_clock_offset(session)
    session.commit()
    return _clock_view()


@router.post("/clock/reset")
def reset_clock(session: Session = Depends(get_session)):
    clock.reset()
    state.save_clock_offset(session)
    state.clear_watermarks(session)  # time moved backwards, so re-read everything once
    session.commit()
    return _clock_view()
