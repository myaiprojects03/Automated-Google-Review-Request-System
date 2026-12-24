"""FastAPI application entry point.

Run from the project folder with:  uvicorn app.main:app --reload
"""

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app import startup_checks, state
from app.auth import (
    CsrfFailed,
    DatabaseLoginThrottle,
    LoginThrottle,
    NotAuthenticated,
    login_enabled,
    require_admin,
)
from app.config import Settings, get_settings
from app.db import get_session, init_db, make_engine
from app.logging_setup import setup_logging
from app.routes import auth_routes, cron, dashboard, email_routes, qb, requests, sim, sync_routes
from app.scheduler import start_scheduler
from app.sources import build_source

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    *,
    start_background_jobs: bool = True,
    http_client: httpx.Client | None = None,
) -> FastAPI:
    """Build the app. Tests pass start_background_jobs=False and a fake http_client."""
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        setup_logging(settings)
        unsafe = startup_checks.problems(settings)
        if unsafe:
            message = "Refusing to start. Fix these settings: " + "; ".join(unsafe)
            logger.error(message)
            raise RuntimeError(message)
        engine = make_engine(settings.database_url)
        init_db(engine)
        session_factory = sessionmaker(engine, expire_on_commit=False)
        app.state.settings = settings
        app.state.engine = engine
        app.state.session_factory = session_factory
        app.state.login_throttle = (
            DatabaseLoginThrottle(session_factory) if settings.serverless else LoginThrottle()
        )
        if not login_enabled(settings):
            logger.warning("ADMIN_PASSWORD or SECRET_KEY is empty, so nobody can log in to the dashboard")
        with session_factory() as session:
            state.load_clock_offset(session)
        app.state.source, app.state.qb_auth = build_source(settings, session_factory, http_client)
        if app.state.qb_auth:
            app.state.qb_auth.protect_stored_tokens()

        # Where no process stays running, an outside timer calls /cron/run instead.
        scheduler = start_scheduler(app) if start_background_jobs and not settings.serverless else None
        logger.info("%s started (QuickBooks mode: %s)", settings.app_name, settings.qb_mode)
        for warning in startup_checks.warnings(settings):
            logger.warning(warning)
        yield
        if scheduler:
            scheduler.shutdown(wait=False)
        engine.dispose()
        logger.info("%s stopped", settings.app_name)

    # The built-in API docs would list every endpoint to anyone, so they are off.
    app = FastAPI(title=settings.app_name, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(NotAuthenticated)
    async def _not_logged_in(request: Request, exc: NotAuthenticated):
        wants_page = request.method == "GET" and "text/html" in request.headers.get("accept", "")
        if wants_page:
            target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            return RedirectResponse(f"/login?next={quote(target, safe='')}", status_code=303)
        return JSONResponse({"detail": "Login required"}, status_code=401)

    @app.exception_handler(CsrfFailed)
    async def _csrf_failed(request: Request, exc: CsrfFailed):
        return PlainTextResponse(
            "This form has expired or did not come from this site. Go back, reload the page and try again.",
            status_code=403,
        )

    def _reload_clock() -> None:
        with app.state.session_factory() as session:
            state.load_clock_offset(session)

    # The demo clock is held in memory. When several copies run, each request
    # reads it again, so moving it in one copy is seen by the others.
    if settings.serverless and settings.qb_mode == "simulated":

        @app.middleware("http")
        async def _current_demo_clock(request: Request, call_next):
            if not request.url.path.startswith("/static/"):
                await run_in_threadpool(_reload_clock)
            return await call_next(request)

    @app.middleware("http")
    async def _security_headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; form-action 'self'; frame-ancestors 'none'",
        )
        if settings.base_url.lower().startswith("https://"):
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000")
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"  # reuse only after checking it is unchanged
        elif not request.url.path.startswith("/unsubscribe"):
            response.headers.setdefault("Cache-Control", "no-store")  # private pages must not be cached
        return response

    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")  # public: just the stylesheet

    # Everything except the pieces below needs the admin login.
    admin_only = [Depends(require_admin)]
    app.include_router(auth_routes.router)  # login page: public
    app.include_router(cron.router)  # for an outside timer: has its own secret
    app.include_router(email_routes.public_router)  # unsubscribe page: public, customers use it
    app.include_router(dashboard.router)  # has its own login check
    app.include_router(sync_routes.router, dependencies=admin_only)
    app.include_router(requests.router, dependencies=admin_only)
    app.include_router(email_routes.router, dependencies=admin_only)
    if settings.qb_mode == "simulated":
        app.include_router(sim.router, dependencies=admin_only)
    else:
        app.include_router(qb.build_router(settings), dependencies=admin_only)

    @app.get("/health")
    def health(session: Session = Depends(get_session)):
        try:
            session.execute(text("SELECT 1"))
        except Exception:
            logger.exception("Health check failed")
            raise HTTPException(status_code=503, detail="database unavailable")
        return {
            "status": "ok",
            "database": "ok",
            "qb_mode": settings.qb_mode,
            "email_mode": settings.email_mode,
            "email_ready": settings.email_ready,
        }

    return app


app = create_app()
