"""Background job that checks for paid invoices on a timer."""

import logging
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI

from app.sync import run_sync

logger = logging.getLogger(__name__)


def _sync_job(app: FastAPI) -> None:
    run_sync(app.state.settings, app.state.session_factory, app.state.source)


def start_scheduler(app: FastAPI) -> BackgroundScheduler:
    settings = app.state.settings
    scheduler = BackgroundScheduler(timezone=timezone.utc)
    scheduler.add_job(
        _sync_job,
        "interval",
        args=[app],
        seconds=settings.poll_interval_seconds,
        id="sync",
        max_instances=1,  # never run two syncs at once
        coalesce=True,  # if the app was busy, run once, not once per missed slot
        next_run_time=datetime.now(timezone.utc) + timedelta(seconds=5),
    )
    scheduler.start()
    logger.info("Checking for paid invoices every %s seconds", settings.poll_interval_seconds)
    return scheduler
