"""Fill an empty database with a few weeks of example activity, for showing the app.

    python -m scripts.load_demo_data

The history is produced by the app itself: the simulated QuickBooks records the
invoices, and the normal sync and email code runs once for each day, with the
app's clock set back and then walked forward to today. Every address is at
example.com and nothing is sent.

It refuses to run unless QB_MODE=simulated, EMAIL_MODE=outbox and the database
has no customers yet, so it can never mix examples into real records.
"""

import sys
from datetime import timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from app import clock, state
from app.config import Settings, get_settings
from app.db import init_db, make_engine
from app.emails import run_emails
from app.models import Customer, ReviewRequest, SimCustomer
from app.reviews import mark_review_received
from app.sources.simulated import SimulatedSource, Simulator, customer_ref, invoice_ref
from app.sync import run_sync
from app.unsubscribe import apply_unsubscribe

HISTORY_DAYS = 40

# (days ago, action, customer, detail). "pay" creates an invoice and pays it.
STORY = [
    (40, "pay", "Maria Gonzalez", 420),
    (37, "review", "Maria Gonzalez", None),
    (20, "pay", "James Okafor", 185),
    (12, "pay", "Grace Mwangi", 260),
    (11, "unsubscribe", "Grace Mwangi", None),
    (10, "pay", "Priya Sharma", 640),
    (9, "pay", "Daniel Kim", 310),
    (6, "pay", "Linda Chen", 95),
    (5, "pay", "Tom Becker", 150),
    (4, "pay", "Sofia Rossi", 780),
    (3, "pay", "Maria Gonzalez", 130),  # asked recently, so this one is skipped
    (2, "pay", "Ahmed Hassan", 220),
    (1, "review", "Daniel Kim", None),  # reviewed after the reminder
    (1, "part_pay", "Oliver Smith", 500),
    (0, "invoice", "Nina Petrova", 340),
]

# Two customers show why a request is skipped.
EMAILS = {"Linda Chen": None, "Tom Becker": "tom.becker@"}


class Refused(Exception):
    """The settings or the database are not suitable for example data."""


def _address(name: str) -> str | None:
    return EMAILS.get(name, name.lower().replace(" ", ".") + "@example.com")


def _check(settings: Settings, session: Session) -> None:
    if settings.qb_mode != "simulated":
        raise Refused("QB_MODE must be 'simulated'. Example data is never added next to QuickBooks data.")
    if settings.email_mode != "outbox":
        raise Refused("EMAIL_MODE must be 'outbox', so that no example email is really sent.")
    if not settings.secret_key.get_secret_value():
        raise Refused("SECRET_KEY is empty; emails need it for their unsubscribe links.")
    for model in (Customer, SimCustomer, ReviewRequest):
        if session.scalar(select(func.count()).select_from(model)):
            raise Refused("The database already has records. Use an empty database for example data.")


def load(settings: Settings, session_factory: sessionmaker[Session]) -> dict[str, int]:
    """Play the story into an empty database. Returns a few counts."""
    with session_factory() as session:
        _check(settings, session)
        state.load_clock_offset(session)

    today = clock.get_offset()  # normally zero
    # Payments in the past must not count as "from before the system went live".
    settings = settings.model_copy(
        update={"go_live_date": (clock.now() - timedelta(days=HISTORY_DAYS + 1)).date()}
    )
    source = SimulatedSource(session_factory)
    customers: dict[str, str] = {}  # name -> simulator id
    sent = reminders = 0

    try:
        for days_ago in range(HISTORY_DAYS, -1, -1):
            clock.set_offset(today - timedelta(days=days_ago))
            events = [event for event in STORY if event[0] == days_ago]

            with session_factory() as session:
                simulator = Simulator(session)
                for _, action, name, amount in events:
                    if action not in ("pay", "part_pay", "invoice"):
                        continue
                    if name not in customers:
                        customers[name] = customer_ref(simulator.create_customer(name, _address(name)).id)
                    invoice = invoice_ref(simulator.create_invoice(customers[name], amount * 100).id)
                    if action == "pay":
                        simulator.pay_invoice(invoice)
                    elif action == "part_pay":
                        simulator.pay_invoice(invoice, amount * 40)
                session.commit()

            synced = run_sync(settings, session_factory, source)
            emailed = run_emails(settings, session_factory)
            for result in (synced, emailed):
                if result.status != "ok":
                    raise RuntimeError(f"Loading stopped: {result.message}")
            sent += emailed.sent
            reminders += emailed.reminders_sent

            with session_factory() as session:
                for _, action, name, _detail in events:
                    if action not in ("review", "unsubscribe"):
                        continue
                    customer = session.scalar(select(Customer).where(Customer.name == name))
                    if action == "unsubscribe":
                        apply_unsubscribe(session, customer)
                    else:
                        request = session.scalar(
                            select(ReviewRequest)
                            .where(ReviewRequest.customer_id == customer.id)
                            .order_by(ReviewRequest.id)
                        )
                        mark_review_received(session, request, settings)
                session.commit()
    finally:
        clock.set_offset(today)

    return {"customers": len(customers), "emails_sent": sent, "reminders_sent": reminders}


def main() -> int:
    settings = get_settings()
    engine = make_engine(settings.database_url)
    try:
        init_db(engine)
        counts = load(settings, sessionmaker(engine, expire_on_commit=False))
    except Refused as exc:
        print(f"Nothing was changed. {exc}")
        return 1
    finally:
        engine.dispose()
    print(
        f"Example data loaded: {counts['customers']} customers, {counts['emails_sent']} review emails, "
        f"{counts['reminders_sent']} reminders (stored only, nothing sent)."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
