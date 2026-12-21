"""Shared helpers for the HTML pages: templates, date display, flash messages."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

from app import clock
from app.models import ActivityLog
from app.auth import (
    FLASH_COOKIE,
    cookie_options,
    csrf_token,
    current_session,
    make_flash,
    read_flash,
)

TEMPLATE_DIR = Path(__file__).parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))  # autoescape is on for .html


def _fmt_datetime(value: datetime | None) -> str:
    if not value:
        return "—"
    return value.astimezone(timezone.utc).strftime("%d %b %Y, %H:%M UTC")


def _fmt_date(value: datetime | date | None) -> str:
    if not value:
        return "—"
    if isinstance(value, datetime):
        value = value.astimezone(timezone.utc)
    return value.strftime("%d %b %Y")


templates.env.filters["dt"] = _fmt_datetime
templates.env.filters["d"] = _fmt_date


def _attention_count(request: Request) -> int:
    """Warnings and errors from the last 7 days: drives the red dot on the bell."""
    try:
        with request.app.state.session_factory() as db:
            return db.scalar(
                select(func.count()).where(
                    ActivityLog.level != "info", ActivityLog.created_at >= clock.now() - timedelta(days=7)
                )
            ) or 0
    except Exception:  # a page must still open if this small lookup fails
        return 0


def greeting() -> str:
    hour = datetime.now().hour  # the server's own clock: right for a local app
    return "Good morning" if hour < 12 else "Good afternoon" if hour < 18 else "Good evening"


def render(request: Request, name: str, status_code: int = 200, **context):
    """Render a page with the values every page needs, and clear any flash message."""
    settings = request.app.state.settings
    session = current_session(request)
    flash = read_flash(settings, request.cookies.get(FLASH_COOKIE))
    offset_days = round(clock.get_offset().total_seconds() / 86400, 1)
    response = templates.TemplateResponse(
        request,
        name,
        {
            "settings": settings,
            "logged_in": session is not None,
            "csrf": csrf_token(settings, session) if session else "",
            "flash": flash,
            "clock_days_ahead": offset_days if offset_days > 0 else 0,
            "now": clock.now(),
            "attention": _attention_count(request) if session else 0,
            **context,
        },
        status_code=status_code,
    )
    if request.cookies.get(FLASH_COOKIE):
        response.delete_cookie(FLASH_COOKIE, path="/")
    return response


def redirect(request: Request, path: str, message: str | None = None, kind: str = "ok") -> RedirectResponse:
    """Send the browser to another page, optionally leaving a one-time message."""
    response = RedirectResponse(path, status_code=303)
    if message:
        settings = request.app.state.settings
        response.set_cookie(FLASH_COOKIE, make_flash(settings, kind, message), **cookie_options(settings, 60))
    return response
