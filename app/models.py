"""Database tables.

customers        one row per QuickBooks customer
review_requests  one row per paid invoice (invoice_id is unique, which is what
                 stops the same invoice from being processed twice)
activity_log     history of events and errors, shown on the dashboard
"""

import enum
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, Enum, Float, ForeignKey, Integer, String, Text, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.types import TypeDecorator

from app import clock


class UTCDateTime(TypeDecorator):
    """Stores datetimes as UTC and always returns timezone-aware UTC values.

    SQLite drops timezone info, so without this a value read back would be
    "naive" and comparing it with clock.now() would raise an error.
    Naive datetimes are rejected on the way in so mistakes surface early.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("Naive datetime not allowed; use a timezone-aware UTC value")
        return value.astimezone(timezone.utc)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class EmailStatus(str, enum.Enum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
    SKIPPED = "skipped"


class ReminderStatus(str, enum.Enum):
    PENDING = "pending"
    SENT = "sent"
    CANCELLED = "cancelled"


class ReviewStatus(str, enum.Enum):
    PENDING = "pending"
    RECEIVED = "received"


def _enum_column(enum_cls: type[enum.Enum]) -> Enum:
    """Store enum values as plain lowercase text with a CHECK constraint."""
    return Enum(
        enum_cls,
        native_enum=False,
        create_constraint=True,
        length=20,
        values_callable=lambda e: [member.value for member in e],
        name=f"ck_{enum_cls.__name__.lower()}",
    )


class Base(DeclarativeBase):
    pass


class Customer(Base):
    __tablename__ = "customers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    qb_customer_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(320))
    # The customer will not be asked again before this moment.
    next_eligible_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    # Set when the customer uses the unsubscribe link; they are never emailed again.
    unsubscribed_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=clock.now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=clock.now, onupdate=clock.now
    )

    requests: Mapped[list["ReviewRequest"]] = relationship(
        back_populates="customer", order_by="ReviewRequest.id"
    )


class ReviewRequest(Base):
    __tablename__ = "review_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    invoice_id: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("customers.id"), index=True)
    payment_date: Mapped[datetime | None] = mapped_column(UTCDateTime)

    # Initial email
    email_status: Mapped[EmailStatus] = mapped_column(
        _enum_column(EmailStatus), default=EmailStatus.PENDING
    )
    skip_reason: Mapped[str | None] = mapped_column(String(200))
    initial_email_sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    email_attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text)

    # Reminder (empty until the initial email has been sent)
    reminder_status: Mapped[ReminderStatus | None] = mapped_column(
        _enum_column(ReminderStatus)
    )
    reminder_due_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    reminder_sent_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    reminder_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    # The last error, or the reason the reminder was cancelled.
    reminder_note: Mapped[str | None] = mapped_column(Text)

    # Set just before an email is handed to the mail server and cleared once the
    # outcome is known. If it is still set after a restart, we do not know
    # whether the email went out, so it is never re-sent automatically.
    send_started_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    # Manual review confirmation
    review_status: Mapped[ReviewStatus] = mapped_column(
        _enum_column(ReviewStatus), default=ReviewStatus.PENDING
    )
    review_received_at: Mapped[datetime | None] = mapped_column(UTCDateTime)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=clock.now)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=clock.now, onupdate=clock.now
    )

    customer: Mapped[Customer] = relationship(back_populates="requests")


class ActivityLog(Base):
    __tablename__ = "activity_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=clock.now, index=True)
    level: Mapped[str] = mapped_column(String(10), index=True)  # info / warning / error
    event: Mapped[str] = mapped_column(String(50))
    message: Mapped[str] = mapped_column(Text)
    # Plain text references (not foreign keys) so log entries outlive and
    # can describe things that are not in the other tables.
    qb_customer_id: Mapped[str | None] = mapped_column(String(64))
    invoice_id: Mapped[str | None] = mapped_column(String(64))


class EmailLog(Base):
    """Every email the app sent (or tried to send): the email history.

    In outbox mode this row is the delivery itself; in smtp mode it is a copy.
    """

    __tablename__ = "email_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    review_request_id: Mapped[int] = mapped_column(ForeignKey("review_requests.id"), index=True)
    kind: Mapped[str] = mapped_column(String(10))  # initial / reminder
    mode: Mapped[str] = mapped_column(String(10))  # outbox / smtp
    recipient: Mapped[str] = mapped_column(String(320))
    subject: Mapped[str] = mapped_column(String(300))
    body_text: Mapped[str] = mapped_column(Text)
    body_html: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(10))  # sent / failed
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=clock.now, index=True)


class SyncState(Base):
    """Small key/value store: sync progress, clock offset, go-live date."""

    __tablename__ = "sync_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime, default=clock.now, onupdate=clock.now
    )


class QBConnection(Base):
    """The connected QuickBooks company. Always a single row with id=1.

    Tokens live here, not in .env, because Intuit replaces the refresh token
    each time it is used. The token columns hold encrypted text (see
    app/secretbox.py), never the tokens themselves.
    """

    __tablename__ = "qb_connection"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    realm_id: Mapped[str] = mapped_column(String(32))
    access_token: Mapped[str] = mapped_column(Text)
    refresh_token: Mapped[str] = mapped_column(Text)
    access_expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    refresh_expires_at: Mapped[datetime] = mapped_column(UTCDateTime)
    connected_at: Mapped[datetime] = mapped_column(UTCDateTime)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime)


class JobLock(Base):
    """Stops two copies of the app running the same job (see app/joblock.py)."""

    __tablename__ = "job_locks"

    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    owner: Mapped[str | None] = mapped_column(String(32))
    expires_at: Mapped[datetime] = mapped_column(UTCDateTime)


class LoginFailure(Base):
    """Wrong passwords, counted here when the app's memory is not shared."""

    __tablename__ = "login_failures"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    client: Mapped[str] = mapped_column(String(64), index=True)
    failed_at: Mapped[float] = mapped_column(Float, index=True)  # seconds, real time


# --- Simulated QuickBooks (used when QB_MODE=simulated) ----------------------
# Amounts are whole cents, to avoid rounding problems with decimals.


class SimCustomer(Base):
    __tablename__ = "sim_customers"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=clock.now)


class SimInvoice(Base):
    __tablename__ = "sim_invoices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    customer_id: Mapped[int] = mapped_column(ForeignKey("sim_customers.id"), index=True)
    total_cents: Mapped[int] = mapped_column(Integer)
    balance_cents: Mapped[int] = mapped_column(Integer)
    voided: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=clock.now)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=clock.now, index=True)


class SimPayment(Base):
    __tablename__ = "sim_payments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    invoice_id: Mapped[int] = mapped_column(ForeignKey("sim_invoices.id"), index=True)
    amount_cents: Mapped[int] = mapped_column(Integer)
    paid_at: Mapped[datetime] = mapped_column(UTCDateTime)
