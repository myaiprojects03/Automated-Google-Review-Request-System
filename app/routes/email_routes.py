"""Sending emails by hand and the email history (admin only), plus the unsubscribe
page, which is public on purpose: customers click it from their inbox.
"""

import html

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_session
from app.emails import run_emails
from app.models import Customer, EmailLog
from app.unsubscribe import apply_unsubscribe, read_token

router = APIRouter(tags=["Emails"])  # needs the admin login (set in main.py)
public_router = APIRouter(tags=["Unsubscribe"])  # open to everyone


@router.post("/emails/run")
def run_now(request: Request):
    """Send any emails and reminders that are due, right now."""
    app = request.app
    return run_emails(app.state.settings, app.state.session_factory).as_dict()


@router.get("/emails")
def list_emails(
    request_id: int | None = None,
    kind: str | None = None,
    status: str | None = None,
    limit: int = 50,
    session: Session = Depends(get_session),
):
    """The email history, newest first. In outbox mode this is the delivery itself."""
    query = select(EmailLog).order_by(EmailLog.id.desc()).limit(max(1, min(limit, 500)))
    if request_id is not None:
        query = query.where(EmailLog.review_request_id == request_id)
    if kind:
        query = query.where(EmailLog.kind == kind)
    if status:
        query = query.where(EmailLog.status == status)
    return [
        {
            "id": e.id,
            "review_request_id": e.review_request_id,
            "kind": e.kind,
            "mode": e.mode,
            "to": e.recipient,
            "subject": e.subject,
            "status": e.status,
            "error": e.error,
            "created_at": e.created_at.isoformat(),
            "body": e.body_text,
        }
        for e in session.scalars(query)
    ]


def _page(title: str, message: str, status_code: int = 200, button: str = "") -> HTMLResponse:
    return HTMLResponse(
        f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(title)}</title>
<style>body{{font-family:Arial,sans-serif;max-width:480px;margin:15vh auto;padding:0 20px;color:#222;text-align:center}}
button{{font-size:16px;padding:10px 22px;border:0;border-radius:6px;background:#2b6cb0;color:#fff;cursor:pointer}}</style>
</head><body><h2>{html.escape(title)}</h2><p>{html.escape(message)}</p>{button}</body></html>""",
        status_code=status_code,
    )


def _customer_for(request: Request, session: Session, token: str) -> Customer:
    customer_id = read_token(request.app.state.settings.secret_key.get_secret_value(), token)
    customer = session.get(Customer, customer_id) if customer_id else None
    if customer is None:
        raise HTTPException(status_code=404, detail="invalid link")
    return customer


@public_router.get("/unsubscribe/{token}", response_class=HTMLResponse)
def unsubscribe_page(token: str, request: Request, session: Session = Depends(get_session)):
    """Shows a confirm button. Opening the link alone changes nothing, because mail
    scanners open links automatically and must not unsubscribe people by accident."""
    try:
        customer = _customer_for(request, session, token)
    except HTTPException:
        return _page("Link not valid", "This unsubscribe link is not valid or has expired.", 404)
    if customer.unsubscribed_at:
        return _page("You are unsubscribed", "You will not receive any more review emails from us.")
    button = f'<form method="post" action="/unsubscribe/{html.escape(token)}"><button type="submit">Unsubscribe</button></form>'
    return _page("Unsubscribe", "Click the button to stop receiving review emails from us.", button=button)


@public_router.post("/unsubscribe/{token}", response_class=HTMLResponse)
def unsubscribe_confirm(token: str, request: Request, session: Session = Depends(get_session)):
    """The confirm button, and also the one-click request that mail apps send."""
    try:
        customer = _customer_for(request, session, token)
    except HTTPException:
        return _page("Link not valid", "This unsubscribe link is not valid or has expired.", 404)
    apply_unsubscribe(session, customer)
    session.commit()
    return _page("You are unsubscribed", "You will not receive any more review emails from us.")
