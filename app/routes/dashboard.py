"""The admin dashboard: pages to look at everything, and buttons to act on it.

Every route needs the admin login. Every form needs its CSRF token.
"""

import csv
import io
import logging
import math
from datetime import date, timedelta, timezone
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session, joinedload

from app import charts, clock, state, stats
from app.auth import require_admin, require_csrf
from app.db import get_session
from app.eligibility import same_customers
from app.emails import run_emails
from app.models import (
    ActivityLog,
    Customer,
    EmailLog,
    EmailStatus,
    ReminderStatus,
    ReviewRequest,
    ReviewStatus,
    SimCustomer,
    SimInvoice,
)
from app.reviews import ActionError, mark_review_received, retry_failed_email
from app.sources.simulated import Simulator, customer_ref, invoice_ref
from app.sync import run_sync
from app.web import greeting, redirect, render

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_admin)], include_in_schema=False)

PAGE_SIZE = 25
MAX_AMOUNT = Decimal("1000000")


# --- small helpers -----------------------------------------------------------------


def _paging(total: int, page: int) -> dict:
    pages = max(1, math.ceil(total / PAGE_SIZE))
    page = min(max(page, 1), pages)
    return {"page": page, "pages": pages, "total": total, "offset": (page - 1) * PAGE_SIZE}


def _like(column, text: str):
    """A case-insensitive 'contains' that treats %, _ and \\ in the text literally."""
    escaped = text.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return func.lower(column).like(f"%{escaped}%", escape="\\")


def _get_request(session: Session, request_id: int) -> ReviewRequest:
    review_request = session.get(ReviewRequest, request_id)
    if review_request is None:
        raise HTTPException(status_code=404, detail="Request not found")
    return review_request


def _split_status(value: str | None) -> tuple[str | None, str]:
    """Stored as 'status:message'."""
    if not value:
        return None, ""
    status, _, message = value.partition(":")
    return status, message


def customer_standing(customer: Customer) -> tuple[str, str]:
    """(label, css class) describing whether we may email this customer now."""
    if customer.unsubscribed_at:
        return "Unsubscribed", "bad"
    if customer.next_eligible_at and customer.next_eligible_at > clock.now():
        return f"Waiting until {customer.next_eligible_at.strftime('%d %b %Y')}", "warn"
    return "Eligible", "good"


def _action_error(request: Request, exc: Exception, back: str):
    return redirect(request, back, str(exc), "error")


# --- overview ------------------------------------------------------------------------


@router.get("/")
def home():
    return RedirectResponse("/dashboard", status_code=303)


@router.get("/dashboard")
def overview(
    request: Request,
    range_key: str = Query(default=stats.DEFAULT_RANGE, alias="range", pattern="^(7|30|90|all)$"),
    session: Session = Depends(get_session),
):
    now = clock.now()
    data = stats.overview_stats(session, range_key, now)
    outcomes = data["outcomes"]

    for kpi in data["kpis"]:
        kpi["chart"] = charts.sparkline(kpi["spark"])
    reasons = []
    for item, tone in zip(data["skip_reasons"], ["blue", "dark", "grey", "grey"]):
        reasons.append({**item, "tone": tone, "pct": round(100 * item["count"] / data["skipped_total"])})

    sync_status, sync_message = _split_status(state.get_state(session, state.SYNC_STATUS))
    email_status, email_message = _split_status(state.get_state(session, state.EMAIL_STATUS))
    problems = session.scalars(
        select(ActivityLog).where(ActivityLog.level != "info").order_by(ActivityLog.id.desc()).limit(6)
    ).all()
    recent = session.scalars(select(ActivityLog).order_by(ActivityLog.id.desc()).limit(8)).all()

    return render(
        request,
        "overview.html",
        active="overview",
        greeting=greeting(),
        ranges=[(key, label) for key, (label, _days) in stats.RANGES.items()],
        data=data,
        window=data["window"],
        queue=data["queue"],
        bars=charts.bar_chart(data["bars"]["values"], data["bars"]["labels"]),
        line=charts.step_line(data["line"]["values"], data["line"]["labels"]),
        gauge=charts.gauge(data["review_rate"]),
        ring=charts.donut(
            [("Requests sent", outcomes["sent"], "blue"), ("Skipped", outcomes["skipped"], "dark"),
             ("Waiting or failed", outcomes["other"], "grey")]
        ),
        reasons=reasons,
        last_sync_at=state.get_state(session, state.LAST_SYNC_AT),
        last_sync_result=state.get_state(session, state.LAST_SYNC_RESULT),
        sync_status=sync_status or "not run yet",
        sync_message=sync_message,
        email_status=email_status or "ok",
        email_message=email_message,
        source_name=request.app.state.source.name,
        problems=problems,
        recent=recent,
    )


# --- requests ------------------------------------------------------------------------


REQUEST_STATUS = "^(|pending|sent|skipped|failed|reviewed)$"


def _request_query(status: str, q: str):
    """The requests matching a status filter and a search, shared by the list and the export."""
    query = select(ReviewRequest).join(Customer)
    if status == "reviewed":
        query = query.where(ReviewRequest.review_status == ReviewStatus.RECEIVED)
    elif status:
        query = query.where(ReviewRequest.email_status == EmailStatus(status))
    if q.strip():
        term = q.strip()
        query = query.where(or_(_like(Customer.name, term), _like(Customer.email, term), _like(ReviewRequest.invoice_id, term)))
    return query


@router.get("/dashboard/requests")
def requests_page(
    request: Request,
    status: str = Query(default="", pattern=REQUEST_STATUS),
    q: str = Query(default="", max_length=100),
    page: int = 1,
    session: Session = Depends(get_session),
):
    query = _request_query(status, q)
    total = session.scalar(select(func.count()).select_from(query.subquery()))
    paging = _paging(total, page)
    rows = session.scalars(
        query.options(joinedload(ReviewRequest.customer))
        .order_by(ReviewRequest.id.desc())
        .offset(paging["offset"])
        .limit(PAGE_SIZE)
    ).all()
    return render(request, "requests.html", active="requests", rows=rows, status=status, q=q, paging=paging)


EXPORT_COLUMNS = [
    "Invoice", "Customer", "Email", "Paid on", "Email status", "Skip reason", "Email sent at",
    "Reminder status", "Reminder due", "Review status", "Review received",
]
EXPORT_LIMIT = 10_000


def _csv_safe(value) -> str:
    """Text for a spreadsheet cell. A leading = + - @ would be run as a formula, so it is defused."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def _iso(value) -> str:
    return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M") if value else ""


# Declared before /dashboard/requests/{request_id} so "export.csv" is not read as an ID.
@router.get("/dashboard/requests/export.csv")
def export_requests(
    status: str = Query(default="", pattern=REQUEST_STATUS),
    q: str = Query(default="", max_length=100),
    session: Session = Depends(get_session),
):
    """The requests (with the same filters as the list) as a spreadsheet file."""
    rows = session.scalars(
        _request_query(status, q).options(joinedload(ReviewRequest.customer)).order_by(ReviewRequest.id).limit(EXPORT_LIMIT)
    ).all()
    out = io.StringIO()
    out.write("\ufeff")  # lets Excel read the file as UTF-8
    writer = csv.writer(out)
    writer.writerow(EXPORT_COLUMNS)
    for r in rows:
        writer.writerow(
            [_csv_safe(v) for v in (
                r.invoice_id, r.customer.name, r.customer.email, _iso(r.payment_date), r.email_status.value,
                r.skip_reason, _iso(r.initial_email_sent_at), r.reminder_status.value if r.reminder_status else "",
                _iso(r.reminder_due_at), r.review_status.value, _iso(r.review_received_at),
            )]
        )
    filename = f"review-requests-{clock.now().strftime('%Y-%m-%d')}.csv"
    return Response(
        out.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/dashboard/requests/{request_id}")
def request_detail(request: Request, request_id: int, session: Session = Depends(get_session)):
    review_request = _get_request(session, request_id)
    emails = session.scalars(
        select(EmailLog).where(EmailLog.review_request_id == request_id).order_by(EmailLog.id)
    ).all()
    history = session.scalars(
        select(ActivityLog).where(ActivityLog.invoice_id == review_request.invoice_id).order_by(ActivityLog.id.desc()).limit(50)
    ).all()
    standing = customer_standing(review_request.customer)
    can_mark = (
        review_request.email_status is EmailStatus.SENT and review_request.review_status is ReviewStatus.PENDING
    )
    return render(
        request,
        "request_detail.html",
        active="requests",
        r=review_request,
        emails=emails,
        history=history,
        standing=standing,
        can_mark=can_mark,
        today=clock.now().date().isoformat(),
        earliest=review_request.payment_date.date().isoformat() if review_request.payment_date else "",
        interrupted="not known whether" in (review_request.last_error or ""),
    )


@router.post("/dashboard/requests/{request_id}/review-received", dependencies=[Depends(require_csrf)])
def review_received(
    request: Request,
    request_id: int,
    received_on: str = Form(default=""),
    session: Session = Depends(get_session),
):
    back = f"/dashboard/requests/{request_id}"
    review_request = _get_request(session, request_id)
    try:
        day = date.fromisoformat(received_on) if received_on.strip() else None
    except ValueError:
        return redirect(request, back, "That is not a valid date.", "error")
    try:
        changed = mark_review_received(session, review_request, request.app.state.settings, day)
    except ActionError as exc:
        session.rollback()
        return _action_error(request, exc, back)
    session.commit()
    if not changed:
        return redirect(request, back, "This review was already marked as received. Nothing changed.")
    cancelled = (
        review_request.reminder_status is ReminderStatus.CANCELLED and review_request.reminder_note == "Review received"
    )
    return redirect(
        request, back,
        "Review recorded."
        + (" The reminder was cancelled." if cancelled else "")
        + f" No new request will be sent to {review_request.customer.name} "
        f"until {review_request.customer.next_eligible_at.strftime('%d %b %Y')}.",
    )


@router.post("/dashboard/requests/{request_id}/retry", dependencies=[Depends(require_csrf)])
def retry_email(request: Request, request_id: int, session: Session = Depends(get_session)):
    back = f"/dashboard/requests/{request_id}"
    review_request = _get_request(session, request_id)
    try:
        retry_failed_email(session, review_request)
    except ActionError as exc:
        session.rollback()
        return _action_error(request, exc, back)
    session.commit()
    return redirect(request, back, "Queued again. It will be checked and sent on the next run (or use Send emails now on the Tools page).")


# --- customers -----------------------------------------------------------------------


@router.get("/dashboard/customers")
def customers_page(
    request: Request,
    q: str = Query(default="", max_length=100),
    page: int = 1,
    session: Session = Depends(get_session),
):
    query = select(Customer)
    if q.strip():
        query = query.where(or_(_like(Customer.name, q.strip()), _like(Customer.email, q.strip()), _like(Customer.qb_customer_id, q.strip())))
    total = session.scalar(select(func.count()).select_from(query.subquery()))
    paging = _paging(total, page)
    customers = session.scalars(query.order_by(Customer.name, Customer.id).offset(paging["offset"]).limit(PAGE_SIZE)).all()

    ids = [c.id for c in customers]
    stats = {
        row[0]: row
        for row in session.execute(
            select(
                ReviewRequest.customer_id,
                func.count(),
                func.max(ReviewRequest.initial_email_sent_at),
                func.sum(case((ReviewRequest.review_status == ReviewStatus.RECEIVED, 1), else_=0)),
            )
            .where(ReviewRequest.customer_id.in_(ids))
            .group_by(ReviewRequest.customer_id)
        )
    }
    rows = [
        {
            "c": c,
            "requests": stats[c.id][1] if c.id in stats else 0,
            "last_sent": stats[c.id][2] if c.id in stats else None,
            "reviews": stats[c.id][3] or 0 if c.id in stats else 0,
            "standing": customer_standing(c),
        }
        for c in customers
    ]
    return render(request, "customers.html", active="customers", rows=rows, q=q, paging=paging)


@router.get("/dashboard/customers/{customer_id}")
def customer_detail(request: Request, customer_id: int, session: Session = Depends(get_session)):
    customer = session.get(Customer, customer_id)
    if customer is None:
        raise HTTPException(status_code=404, detail="Customer not found")
    related = [c for c in same_customers(session, customer) if c.id != customer.id]
    requests_ = session.scalars(
        select(ReviewRequest).where(ReviewRequest.customer_id == customer.id).order_by(ReviewRequest.id.desc())
    ).all()
    return render(
        request, "customer_detail.html", active="customers", c=customer, related=related,
        rows=requests_, standing=customer_standing(customer),
    )


# --- email history and activity log --------------------------------------------------


@router.get("/dashboard/emails")
def emails_page(
    request: Request,
    kind: str = Query(default="", pattern="^(|initial|reminder)$"),
    status: str = Query(default="", pattern="^(|sent|failed)$"),
    page: int = 1,
    session: Session = Depends(get_session),
):
    query = select(EmailLog)
    if kind:
        query = query.where(EmailLog.kind == kind)
    if status:
        query = query.where(EmailLog.status == status)
    total = session.scalar(select(func.count()).select_from(query.subquery()))
    paging = _paging(total, page)
    rows = session.scalars(query.order_by(EmailLog.id.desc()).offset(paging["offset"]).limit(PAGE_SIZE)).all()
    return render(request, "emails.html", active="emails", rows=rows, kind=kind, status=status, paging=paging)


@router.get("/dashboard/log")
def log_page(
    request: Request,
    level: str = Query(default="", pattern="^(|problems|info|warning|error)$"),
    q: str = Query(default="", max_length=100),
    page: int = 1,
    session: Session = Depends(get_session),
):
    query = select(ActivityLog)
    if level == "problems":
        query = query.where(ActivityLog.level != "info")
    elif level:
        query = query.where(ActivityLog.level == level)
    if q.strip():
        query = query.where(or_(_like(ActivityLog.message, q.strip()), _like(ActivityLog.event, q.strip()), _like(ActivityLog.invoice_id, q.strip())))
    total = session.scalar(select(func.count()).select_from(query.subquery()))
    paging = _paging(total, page)
    rows = session.scalars(query.order_by(ActivityLog.id.desc()).offset(paging["offset"]).limit(PAGE_SIZE)).all()
    return render(request, "log.html", active="log", rows=rows, level=level, q=q, paging=paging)


# --- tools: run things now, simulator, QuickBooks connection --------------------------


def _invoice_rows(session: Session) -> tuple[list[SimCustomer], list[dict]]:
    customers = session.scalars(select(SimCustomer).order_by(SimCustomer.id)).all()
    by_id = {c.id: c for c in customers}
    invoices = session.scalars(select(SimInvoice).order_by(SimInvoice.id.desc()).limit(40)).all()
    rows = []
    for invoice in invoices:
        if invoice.voided:
            label, css = "Voided", "muted"
        elif invoice.balance_cents == 0:
            label, css = "Paid", "good"
        elif invoice.balance_cents < invoice.total_cents:
            label, css = "Partly paid", "warn"
        else:
            label, css = "Unpaid", "muted"
        rows.append(
            {
                "ref": invoice_ref(invoice.id),
                "customer": by_id[invoice.customer_id].name,
                "total": invoice.total_cents / 100,
                "balance": invoice.balance_cents / 100,
                "label": label,
                "css": css,
                "payable": not invoice.voided and invoice.balance_cents > 0,
                "voidable": not invoice.voided,
            }
        )
    return customers, rows


@router.get("/dashboard/tools")
def tools_page(request: Request, session: Session = Depends(get_session)):
    settings = request.app.state.settings
    context: dict = {"active": "tools"}
    if settings.qb_mode == "simulated":
        customers, invoices = _invoice_rows(session)
        context.update(
            sim_customers=[{"ref": customer_ref(c.id), "name": c.name, "email": c.email} for c in customers],
            sim_invoices=invoices,
        )
    else:
        auth = request.app.state.qb_auth
        context.update(qb={"configured": auth.configured, **auth.status()})
    return render(request, "tools.html", **context)


@router.post("/dashboard/tools/sync", dependencies=[Depends(require_csrf)])
def tools_sync(request: Request):
    app = request.app
    result = run_sync(app.state.settings, app.state.session_factory, app.state.source)
    kind = "ok" if result.status == "ok" else "error"
    return redirect(request, "/dashboard/tools", f"Sync: {result.message}", kind)


@router.post("/dashboard/tools/emails", dependencies=[Depends(require_csrf)])
def tools_emails(request: Request):
    app = request.app
    result = run_emails(app.state.settings, app.state.session_factory)
    kind = "ok" if result.status == "ok" else "error"
    return redirect(request, "/dashboard/tools", f"Emails: {result.message}", kind)


@router.post("/dashboard/tools/qb-disconnect", dependencies=[Depends(require_csrf)])
def tools_qb_disconnect(request: Request):
    if request.app.state.settings.qb_mode != "sandbox":
        raise HTTPException(status_code=404)
    request.app.state.qb_auth.disconnect()
    return redirect(request, "/dashboard/tools", "Disconnected from QuickBooks.")


def _amount(text: str) -> int:
    """Dollars typed by the admin, as whole cents. Raises ValueError with a plain message."""
    try:
        value = Decimal(text.strip())
    except InvalidOperation:
        raise ValueError("That is not a valid amount.")
    if not value.is_finite() or value <= 0 or value > MAX_AMOUNT or value != value.quantize(Decimal("0.01")):
        raise ValueError("Enter an amount above 0 with at most 2 decimals, for example 150.00.")
    return int((value * 100).to_integral_value())


def _simulator_only(request: Request) -> None:
    if request.app.state.settings.qb_mode != "simulated":
        raise HTTPException(status_code=404)


def _sim_action(request: Request, session: Session, action, success: str):
    _simulator_only(request)
    try:
        result = action(Simulator(session))
        session.commit()
    except ValueError as exc:
        session.rollback()
        return redirect(request, "/dashboard/tools#simulator", str(exc), "error")
    return redirect(request, "/dashboard/tools#simulator", success.replace("{result}", str(result)))


sim = APIRouter(prefix="/dashboard/tools/sim", dependencies=[Depends(require_csrf)])


@sim.post("/customer")
def sim_customer(request: Request, name: str = Form(default=""), email: str = Form(default=""), session: Session = Depends(get_session)):
    return _sim_action(
        request, session, lambda s: s.create_customer(name.strip(), email.strip() or None).name, "Created customer {result}."
    )


@sim.post("/customer-email")
def sim_customer_email(request: Request, customer_id: str = Form(default=""), email: str = Form(default=""), session: Session = Depends(get_session)):
    return _sim_action(
        request, session, lambda s: s.set_customer_email(customer_id, email.strip() or None).name,
        "Updated the email address of {result}.",
    )


@sim.post("/invoice")
def sim_invoice(request: Request, customer_id: str = Form(default=""), amount: str = Form(default=""), session: Session = Depends(get_session)):
    return _sim_action(
        request, session, lambda s: invoice_ref(s.create_invoice(customer_id, _amount(amount)).id), "Created invoice {result} (unpaid)."
    )


@sim.post("/pay")
def sim_pay(request: Request, invoice_id: str = Form(default=""), amount: str = Form(default=""), session: Session = Depends(get_session)):
    return _sim_action(
        request, session,
        lambda s: s.pay_invoice(invoice_id, _amount(amount) if amount.strip() else None).balance_cents,
        "Payment recorded. Run a sync to pick it up.",
    )


@sim.post("/touch")
def sim_touch(request: Request, invoice_id: str = Form(default=""), session: Session = Depends(get_session)):
    return _sim_action(request, session, lambda s: s.touch_invoice(invoice_id), "Replayed the payment event.")


@sim.post("/void")
def sim_void(request: Request, invoice_id: str = Form(default=""), session: Session = Depends(get_session)):
    return _sim_action(request, session, lambda s: s.void_invoice(invoice_id), "Invoice voided.")


@sim.post("/clock-advance")
def sim_clock_advance(request: Request, days: int = Form(default=0), session: Session = Depends(get_session)):
    _simulator_only(request)
    if not 1 <= days <= 1000:
        return redirect(request, "/dashboard/tools#simulator", "Enter a number of days between 1 and 1000.", "error")
    clock.advance(timedelta(days=days))
    state.save_clock_offset(session)
    session.commit()
    return redirect(request, "/dashboard/tools#simulator", f"The app's clock moved forward {days} day(s).")


@sim.post("/clock-reset")
def sim_clock_reset(request: Request, session: Session = Depends(get_session)):
    _simulator_only(request)
    clock.reset()
    state.save_clock_offset(session)
    state.clear_watermarks(session)
    session.commit()
    return redirect(request, "/dashboard/tools#simulator", "The app's clock is back to real time.")


router.include_router(sim)
