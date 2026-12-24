"""Sends the review request emails and the one reminder.

One run (run_emails) does, in order:

1. Recover from a crash: an email that was being handed to the mail server when
   the app stopped has an unknown outcome. It is flagged, never re-sent.
2. Send the first email to every request the eligibility rules cleared.
3. Send reminders that are due, after checking again that they still make sense.

Safety rules:
- An email is only retried when we know the attempt failed. A "send started"
  marker is saved before the mail server is contacted, so a crash in the middle
  can never lead to a duplicate.
- Permanent failures (the server rejected the address) are not retried. Others
  are retried on later runs, up to EMAIL_MAX_ATTEMPTS, and a failing mail
  server stops the rest of the run so it is not hammered.
- At most one reminder is ever sent per request.
"""

import logging
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app import clock, state
from app.config import Settings
from app.eligibility import process_pending, same_customers
from app.joblock import Lease, job_lock
from app.email_templates import Template, TemplateError, Templates, load_templates, render
from app.emailcheck import check_email
from app.events import log_event, note_status
from app.mailer import DeliveryError, Mailer, MailerNotReady, OutgoingEmail, build_mailer
from app.models import (
    Customer,
    EmailLog,
    EmailStatus,
    ReminderStatus,
    ReviewRequest,
    ReviewStatus,
)
from app.timeutil import add_months
from app.unsubscribe import unsubscribe_url

logger = logging.getLogger(__name__)

@dataclass
class EmailRunResult:
    status: str = "ok"  # ok / not_ready / error / busy
    message: str = ""
    sent: int = 0
    reminders_sent: int = 0
    reminders_cancelled: int = 0
    will_retry: int = 0  # failed this time, will be tried again
    failed: int = 0  # gave up
    interrupted: int = 0  # outcome unknown after a crash; flagged, not re-sent

    def as_dict(self) -> dict:
        return asdict(self)


def run_emails(
    settings: Settings, session_factory: sessionmaker[Session], mailer: Mailer | None = None
) -> EmailRunResult:
    """Run one round of sending. Never raises; problems are logged and returned."""
    try:
        with job_lock(session_factory) as lease:
            if lease is None:
                return EmailRunResult(status="busy", message="Another sync or email run is already in progress")
            return _run(settings, session_factory, mailer, lease)
    except Exception as exc:  # the database could not be reached to take the lock
        logger.exception("Could not start the email run")
        return EmailRunResult(status="error", message=f"Could not start: {exc.__class__.__name__}")


def _run(
    settings: Settings, session_factory: sessionmaker[Session], mailer: Mailer | None, lease: Lease
) -> EmailRunResult:
    result = EmailRunResult()
    try:
        if not settings.secret_key.get_secret_value():
            raise MailerNotReady("SECRET_KEY is empty, so unsubscribe links cannot be made. Set it in .env")
        templates = load_templates(settings.email_templates_file)
        mailer = mailer or build_mailer(settings)
    except TemplateError as exc:
        return _fail(session_factory, "error", f"Email templates: {exc}", "error")
    except MailerNotReady as exc:
        return _fail(session_factory, "not_ready", str(exc), "warning")

    try:
        _recover_interrupted(session_factory, result)

        keep_going = True
        for request_id in _cleared_requests(session_factory, settings):
            if not lease.renew() or not _send_initial(
                settings, session_factory, templates, mailer, request_id, result
            ):
                keep_going = False
                break
        if keep_going:
            for request_id in _due_reminders(session_factory):
                if not lease.renew() or not _send_reminder(
                    settings, session_factory, templates, mailer, request_id, result
                ):
                    break

        result.message = (
            f"{result.sent} sent, {result.reminders_sent} reminder(s) sent, "
            f"{result.reminders_cancelled} reminder(s) cancelled, "
            f"{result.will_retry} to retry, {result.failed} failed"
        )
        with session_factory() as session:
            note_status(session, state.EMAIL_STATUS, "email", "ok", "", "info")
            session.commit()
        return result
    except Exception as exc:  # a bug or database problem: report it, never crash the scheduler
        logger.exception("Unexpected error while sending emails")
        return _fail(session_factory, "error", f"Unexpected error: {exc.__class__.__name__}: {exc}", "error")


# --- step 1: crash recovery ------------------------------------------------------


def _recover_interrupted(session_factory: sessionmaker[Session], result: EmailRunResult) -> None:
    with session_factory() as session:
        stuck = session.scalars(select(ReviewRequest).where(ReviewRequest.send_started_at.is_not(None))).all()
        for request in stuck:
            request.send_started_at = None
            result.interrupted += 1
            note = (
                "Interrupted while sending, so it is not known whether the email was delivered. "
                "Not retried automatically, to avoid sending a duplicate."
            )
            if request.email_status is EmailStatus.PENDING:
                request.email_status = EmailStatus.FAILED
                request.last_error = note
                log_event(session, "error", "email_interrupted", f"Invoice {request.invoice_id}: {note}",
                          invoice_id=request.invoice_id, qb_customer_id=request.customer.qb_customer_id)
            elif request.reminder_status is ReminderStatus.PENDING:
                request.reminder_status = ReminderStatus.CANCELLED
                request.reminder_note = note
                log_event(session, "error", "reminder_interrupted", f"Invoice {request.invoice_id} reminder: {note}",
                          invoice_id=request.invoice_id, qb_customer_id=request.customer.qb_customer_id)
        session.commit()


# --- step 2: first emails --------------------------------------------------------


def _cleared_requests(session_factory: sessionmaker[Session], settings: Settings) -> list[int]:
    """Apply the eligibility rules and return the requests that may be emailed."""
    with session_factory() as session:
        decided = process_pending(session, settings)
        session.commit()
        return decided.eligible_ids


def _compose(settings: Settings, template: Template, customer: Customer) -> OutgoingEmail:
    link = unsubscribe_url(settings, customer.id)
    rendered = render(
        template,
        customer_name=customer.name,
        company_name=settings.company_name,
        review_link=settings.review_link,
        unsubscribe_link=link,
    )
    return OutgoingEmail(
        to=customer.email.strip(),
        subject=rendered.subject,
        text=rendered.text,
        html=rendered.html,
        unsubscribe_url=link,
    )


def _record_email(
    session: Session, request: ReviewRequest, kind: str, mailer: Mailer, email: OutgoingEmail,
    status: str, error: str | None = None,
) -> None:
    session.add(
        EmailLog(
            review_request_id=request.id,
            kind=kind,
            mode=mailer.mode,
            recipient=email.to,
            subject=email.subject[:300],
            body_text=email.text,
            body_html=email.html,
            status=status,
            error=error[:500] if error else None,
        )
    )


def _send_initial(
    settings: Settings,
    session_factory: sessionmaker[Session],
    templates: Templates,
    mailer: Mailer,
    request_id: int,
    result: EmailRunResult,
) -> bool:
    """Send the first email. Returns False if the run should stop (mail server trouble)."""
    with session_factory() as session:
        request = session.get(ReviewRequest, request_id)
        if request is None or request.email_status is not EmailStatus.PENDING:
            return True
        customer = request.customer
        email = _compose(settings, templates.initial, customer)

        # Save the marker BEFORE contacting the mail server (see module notes).
        request.send_started_at = clock.now()
        request.email_attempts += 1
        attempt = request.email_attempts
        session.commit()

        try:
            mailer.deliver(email)
        except DeliveryError as exc:
            request.send_started_at = None
            request.last_error = str(exc)[:500]
            _record_email(session, request, "initial", mailer, email, "failed", str(exc))
            if exc.permanent or attempt >= settings.email_max_attempts:
                request.email_status = EmailStatus.FAILED
                result.failed += 1
                log_event(session, "error", "email_failed",
                          f"Review request for invoice {request.invoice_id} could not be sent: {exc}",
                          invoice_id=request.invoice_id, qb_customer_id=customer.qb_customer_id)
            else:
                result.will_retry += 1
                log_event(session, "warning", "email_retry",
                          f"Invoice {request.invoice_id}: attempt {attempt} of {settings.email_max_attempts} "
                          f"failed ({exc}); will try again",
                          invoice_id=request.invoice_id, qb_customer_id=customer.qb_customer_id)
            session.commit()
            return exc.permanent  # a rejected address is that customer's problem; a down server is everyone's

        now = clock.now()
        request.email_status = EmailStatus.SENT
        request.initial_email_sent_at = now
        request.send_started_at = None
        request.last_error = None
        request.reminder_status = ReminderStatus.PENDING
        request.reminder_due_at = now + timedelta(days=settings.reminder_after_days)
        waiting_until = add_months(now, settings.suppression_months)
        if customer.next_eligible_at is None or customer.next_eligible_at < waiting_until:
            customer.next_eligible_at = waiting_until
        _record_email(session, request, "initial", mailer, email, "sent")
        log_event(session, "info", "email_sent",
                  f"Review request emailed to {customer.name} (invoice {request.invoice_id}); "
                  f"reminder due {request.reminder_due_at.date().isoformat()}",
                  invoice_id=request.invoice_id, qb_customer_id=customer.qb_customer_id)
        session.commit()
        result.sent += 1
        return True


# --- step 3: reminders -----------------------------------------------------------


def _due_reminders(session_factory: sessionmaker[Session]) -> list[int]:
    with session_factory() as session:
        return list(
            session.scalars(
                select(ReviewRequest.id)
                .where(
                    ReviewRequest.email_status == EmailStatus.SENT,
                    ReviewRequest.reminder_status == ReminderStatus.PENDING,
                    ReviewRequest.reminder_due_at <= clock.now(),
                )
                .order_by(ReviewRequest.reminder_due_at, ReviewRequest.id)
            )
        )


def _reminder_block_reason(
    session: Session, request: ReviewRequest, settings: Settings, now: datetime
) -> str | None:
    """Why this reminder should be cancelled instead of sent, or None if it is fine."""
    customer = request.customer
    same = same_customers(session, customer)
    ids = [c.id for c in same]

    # Only a review left since this request's email counts. An older one answered
    # an earlier request, and this one still deserves its reminder. Compared by
    # day, because the admin records a past review by date alone.
    sent_day = request.initial_email_sent_at.replace(hour=0, minute=0, second=0, microsecond=0)
    if session.scalar(
        select(ReviewRequest.id).where(
            ReviewRequest.customer_id.in_(ids),
            ReviewRequest.review_status == ReviewStatus.RECEIVED,
            ReviewRequest.review_received_at >= sent_day,
        )
    ):
        return "Review already received"
    if any(c.unsubscribed_at for c in same):
        return "Customer unsubscribed"
    if not check_email(customer.email).valid:
        return "No valid email address on file any more"
    if now - request.reminder_due_at > timedelta(days=settings.reminder_max_delay_days):
        return f"Reminder was more than {settings.reminder_max_delay_days} days late, so it was not sent"
    return None


def _send_reminder(
    settings: Settings,
    session_factory: sessionmaker[Session],
    templates: Templates,
    mailer: Mailer,
    request_id: int,
    result: EmailRunResult,
) -> bool:
    with session_factory() as session:
        request = session.get(ReviewRequest, request_id)
        if (
            request is None
            or request.email_status is not EmailStatus.SENT
            or request.reminder_status is not ReminderStatus.PENDING
        ):
            return True
        customer = request.customer
        now = clock.now()

        reason = _reminder_block_reason(session, request, settings, now)
        if reason:
            request.reminder_status = ReminderStatus.CANCELLED
            request.reminder_note = reason
            log_event(session, "info", "reminder_cancelled",
                      f"Reminder for invoice {request.invoice_id} cancelled: {reason}",
                      invoice_id=request.invoice_id, qb_customer_id=customer.qb_customer_id)
            session.commit()
            result.reminders_cancelled += 1
            return True

        email = _compose(settings, templates.reminder, customer)
        request.send_started_at = now
        request.reminder_attempts += 1
        attempt = request.reminder_attempts
        session.commit()

        try:
            mailer.deliver(email)
        except DeliveryError as exc:
            request.send_started_at = None
            request.reminder_note = str(exc)[:500]
            _record_email(session, request, "reminder", mailer, email, "failed", str(exc))
            if exc.permanent or attempt >= settings.email_max_attempts:
                request.reminder_status = ReminderStatus.CANCELLED
                request.reminder_note = f"Gave up: {exc}"[:500]
                result.failed += 1
                log_event(session, "error", "reminder_failed",
                          f"Reminder for invoice {request.invoice_id} could not be sent: {exc}",
                          invoice_id=request.invoice_id, qb_customer_id=customer.qb_customer_id)
            else:
                result.will_retry += 1
                log_event(session, "warning", "reminder_retry",
                          f"Invoice {request.invoice_id} reminder: attempt {attempt} of "
                          f"{settings.email_max_attempts} failed ({exc}); will try again",
                          invoice_id=request.invoice_id, qb_customer_id=customer.qb_customer_id)
            session.commit()
            return exc.permanent

        request.reminder_status = ReminderStatus.SENT
        request.reminder_sent_at = clock.now()
        request.reminder_note = None
        request.send_started_at = None
        _record_email(session, request, "reminder", mailer, email, "sent")
        log_event(session, "info", "reminder_sent",
                  f"Reminder emailed to {customer.name} (invoice {request.invoice_id})",
                  invoice_id=request.invoice_id, qb_customer_id=customer.qb_customer_id)
        session.commit()
        result.reminders_sent += 1
        return True


def _fail(session_factory: sessionmaker[Session], status: str, message: str, level: str) -> EmailRunResult:
    try:
        with session_factory() as session:
            note_status(session, state.EMAIL_STATUS, "email", status, message, level)
            session.commit()
    except Exception:
        logger.exception("Could not record the email problem")
    return EmailRunResult(status=status, message=message)
