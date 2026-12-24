"""Background job: look for paid invoices, then send whatever emails are due."""

import logging
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.background import BackgroundScheduler
from fastapi import FastAPI

from app.emails import EmailRunResult, run_emails
from app.sync import SyncResult, run_sync

logger = logging.getLogger(__name__)


def _cycle_job(app: FastAPI) -> tuple[SyncResult, EmailRunResult]:
    """One sync, then one round of emails. They run one after the other on purpose,
    so an invoice found now can be emailed in the same pass.

    Emails run even if the sync failed: reminders are due no matter what
    QuickBooks is doing."""
    settings, session_factory = app.state.settings, app.state.session_factory
    synced = SyncResult(status="error", message="The sync crashed; see the log")
    emailed = EmailRunResult(status="error", message="The email run crashed; see the log")
    try:
        synced = run_sync(settings, session_factory, app.state.source)
    except Exception:
        logger.exception("Sync crashed")
    try:
        emailed = run_emails(settings, session_factory)
    except Exception:
        logger.exception("Email run crashed")
    return synced, emailed


def start_scheduler(app: FastAPI) -> BackgroundScheduler:
    settings = app.state.settings
    scheduler = BackgroundScheduler(timezone=timezone.utc)
    scheduler.add_job(
        _cycle_job,
        "interval",
        args=[app],
        seconds=settings.poll_interval_seconds,
        id="cycle",
        max_instances=1,  # never run two cycles at once
        coalesce=True,  # if the app was busy, run once, not once per missed slot
        next_run_time=datetime.now(timezone.utc) + timedelta(seconds=5),
    )
    scheduler.start()
    logger.info(
        "Checking for paid invoices and sending emails every %s seconds (email mode: %s)",
        settings.poll_interval_seconds,
        settings.email_mode,
    )
    return scheduler
