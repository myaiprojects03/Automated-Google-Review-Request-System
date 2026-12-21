"""FastAPI application entry point.

Run from the project folder with:  uvicorn app.main:app --reload
"""

import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import Depends, FastAPI, HTTPException
from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app import state
from app.config import Settings, get_settings
from app.db import get_session, init_db, make_engine
from app.logging_setup import setup_logging
from app.routes import email_routes, qb, requests, sim, sync_routes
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
        engine = make_engine(settings.database_url)
        init_db(engine)
        session_factory = sessionmaker(engine, expire_on_commit=False)
        app.state.settings = settings
        app.state.engine = engine
        app.state.session_factory = session_factory
        with session_factory() as session:
            state.load_clock_offset(session)
        app.state.source, app.state.qb_auth = build_source(settings, session_factory, http_client)

        scheduler = start_scheduler(app) if start_background_jobs else None
        logger.info("%s started (QuickBooks mode: %s)", settings.app_name, settings.qb_mode)
        if not settings.email_ready:
            logger.warning("EMAIL_MODE is smtp but the SMTP settings are incomplete")
        yield
        if scheduler:
            scheduler.shutdown(wait=False)
        engine.dispose()
        logger.info("%s stopped", settings.app_name)

    app = FastAPI(title=settings.app_name, lifespan=lifespan)

    app.include_router(sync_routes.router)
    app.include_router(requests.router)
    app.include_router(email_routes.router)
    if settings.qb_mode == "simulated":
        app.include_router(sim.router)
    else:
        app.include_router(qb.build_router(settings))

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
