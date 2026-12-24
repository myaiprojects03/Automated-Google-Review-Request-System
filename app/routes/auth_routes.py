"""Login and logout."""

import logging

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import (
    SESSION_COOKIE,
    SESSION_SECONDS,
    cookie_options,
    current_session,
    issue_session,
    login_enabled,
    password_matches,
    require_csrf,
    safe_next,
)
from app.db import get_session
from app.events import log_event
from app.web import render

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Login"])


def _client(request: Request) -> str:
    """The visitor's address, used to slow down password guessing.

    Behind a reverse proxy every connection comes from the proxy, so the address
    is read from X-Forwarded-For. Each proxy adds one entry at the end; only the
    entries added by our own proxies (TRUSTED_PROXY_HOPS) can be believed,
    because a visitor can put anything in front of them.
    """
    hops = request.app.state.settings.trusted_proxy_hops
    if hops:
        header = ",".join(request.headers.getlist("x-forwarded-for"))
        forwarded = [part.strip() for part in header.split(",") if part.strip()]
        if len(forwarded) >= hops:
            return forwarded[-hops][:64]
    return request.client.host if request.client else "unknown"


@router.get("/login", include_in_schema=False)
def login_page(request: Request, next: str | None = None):
    if current_session(request):
        return RedirectResponse(safe_next(next), status_code=303)
    return render(request, "login.html", next=safe_next(next), enabled=login_enabled(request.app.state.settings))


@router.post("/login", include_in_schema=False)
def login(
    request: Request,
    password: str = Form(default=""),
    next: str = Form(default=""),
    session: Session = Depends(get_session),
):
    settings = request.app.state.settings
    throttle = request.app.state.login_throttle
    client = _client(request)
    target = safe_next(next)

    def refuse(message: str, status_code: int):
        return render(request, "login.html", status_code=status_code, next=target,
                      enabled=login_enabled(settings), error=message)

    if not login_enabled(settings):
        return refuse("Login is turned off because ADMIN_PASSWORD or SECRET_KEY is not set in .env.", 503)

    wait = throttle.seconds_locked(client)
    if wait:
        return refuse(f"Too many wrong passwords. Try again in {max(1, wait // 60)} minute(s).", 429)

    if not password_matches(settings, password):
        throttle.record_failure(client)
        log_event(session, "warning", "login_failed", "A wrong admin password was entered")
        session.commit()
        return refuse("That password is not correct.", 401)

    throttle.record_success(client)
    log_event(session, "info", "login", "Admin logged in")
    session.commit()
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(SESSION_COOKIE, issue_session(settings), **cookie_options(settings, SESSION_SECONDS))
    return response


@router.post("/logout", include_in_schema=False, dependencies=[Depends(require_csrf)])
def logout():
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response
