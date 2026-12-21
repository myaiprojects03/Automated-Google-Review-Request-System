"""Sign in with QuickBooks (only used when QB_MODE=sandbox)."""

import html
from urllib.parse import urlparse

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app.config import Settings
from app.sources.base import SourceError


def _page(title: str, message: str, status_code: int = 200) -> HTMLResponse:
    body = (
        f"<!doctype html><title>{html.escape(title)}</title>"
        f"<body style='font-family:sans-serif;max-width:40rem;margin:3rem auto'>"
        f"<h2>{html.escape(title)}</h2><p>{html.escape(message)}</p>"
        f"<p><a href='/qb/status'>Connection status</a></p></body>"
    )
    return HTMLResponse(body, status_code=status_code)


def build_router(settings: Settings) -> APIRouter:
    router = APIRouter(prefix="", tags=["QuickBooks"])
    # The path comes from QB_REDIRECT_URI so it always matches what Intuit has on file.
    callback_path = urlparse(settings.qb_redirect_uri).path or "/auth/callback"

    @router.get("/qb/status")
    def qb_status(request: Request):
        auth = request.app.state.qb_auth
        return {"keys_configured": auth.configured, **auth.status()}

    @router.get("/qb/connect")
    def qb_connect(request: Request):
        """Send the browser to Intuit to sign in and pick the sandbox company."""
        auth = request.app.state.qb_auth
        if not auth.configured:
            return _page("Not configured", "Set QB_CLIENT_ID and QB_CLIENT_SECRET in .env, then restart.", 400)
        try:
            state = auth.make_state()
        except SourceError as exc:
            return _page("Cannot connect", str(exc), 400)
        return RedirectResponse(auth.authorization_url(state))

    @router.get(callback_path, include_in_schema=False)
    def qb_callback(
        request: Request,
        code: str | None = None,
        state: str | None = None,
        realmId: str | None = None,
        error: str | None = None,
    ):
        auth = request.app.state.qb_auth
        if error:
            return _page("Sign-in cancelled", f"Intuit reported: {error}", 400)
        if not auth.verify_state(state):
            return _page("Sign-in rejected", "The sign-in response was not recognised or has expired. Start again at /qb/connect.", 400)
        if not code or not realmId:
            return _page("Sign-in incomplete", "Intuit did not send a code and company ID.", 400)
        try:
            auth.exchange_code(code, realmId)
        except SourceError as exc:
            return _page("Connection failed", str(exc), 502)
        return RedirectResponse("/qb/status", status_code=303)

    @router.post("/qb/disconnect")
    def qb_disconnect(request: Request):
        request.app.state.qb_auth.disconnect()
        return {"connected": False}

    return router
