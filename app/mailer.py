"""Hands finished emails to the outside world.

OutboxMailer  delivers nothing: the saved email history *is* the delivery. Used
              for demos and for development.
SmtpMailer    sends through a real SMTP server, such as Mailtrap's test inbox.
"""

import logging
import smtplib
import ssl
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Protocol

from app.config import Settings

logger = logging.getLogger(__name__)

SMTP_TIMEOUT_SECONDS = 20
_THIS_COMPUTER = {"localhost", "127.0.0.1", "::1"}


class MailerNotReady(Exception):
    """Email cannot be sent until the settings are completed."""


class DeliveryError(Exception):
    """One delivery attempt failed.

    permanent=True means trying again cannot help (for example the server
    rejected the recipient). permanent=False means it might work later.
    """

    def __init__(self, message: str, permanent: bool):
        super().__init__(message)
        self.permanent = permanent


@dataclass(frozen=True)
class OutgoingEmail:
    to: str
    subject: str
    text: str
    html: str
    unsubscribe_url: str
    extra_headers: dict[str, str] = field(default_factory=dict)


class Mailer(Protocol):
    mode: str

    def deliver(self, email: OutgoingEmail) -> None:
        """Send the email or raise DeliveryError."""
        ...


def build_message(email: OutgoingEmail, sender: str) -> EmailMessage:
    message = EmailMessage()
    message["From"] = sender
    message["To"] = email.to
    message["Subject"] = email.subject
    message["Date"] = formatdate(localtime=False)
    message["Message-ID"] = make_msgid(domain=sender.rpartition("@")[2] or "localhost")
    # Lets mail apps show their own "unsubscribe" button.
    message["List-Unsubscribe"] = f"<{email.unsubscribe_url}>"
    message["List-Unsubscribe-Post"] = "List-Unsubscribe=One-Click"
    for name, value in email.extra_headers.items():
        message[name] = value
    message.set_content(email.text)
    message.add_alternative(email.html, subtype="html")
    return message


class OutboxMailer:
    mode = "outbox"

    def deliver(self, email: OutgoingEmail) -> None:
        return None


class SmtpMailer:
    mode = "smtp"

    def __init__(self, settings: Settings):
        if not settings.smtp_configured:
            raise MailerNotReady(
                "EMAIL_MODE is smtp but SMTP_HOST, SMTP_USER, SMTP_PASSWORD and SMTP_FROM are not all set"
            )
        self._settings = settings

    def deliver(self, email: OutgoingEmail) -> None:
        s = self._settings
        message = build_message(email, s.smtp_from)
        context = ssl.create_default_context()
        try:
            if s.smtp_port == 465:  # encrypted from the first byte
                client = smtplib.SMTP_SSL(s.smtp_host, s.smtp_port, timeout=SMTP_TIMEOUT_SECONDS, context=context)
            else:
                client = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=SMTP_TIMEOUT_SECONDS)
            with client:
                client.ehlo()
                if s.smtp_port != 465:
                    if client.has_extn("starttls"):
                        client.starttls(context=context)
                        client.ehlo()
                    elif s.smtp_host.lower() not in _THIS_COMPUTER:
                        raise DeliveryError(
                            "The mail server offers no encryption, so the password was not sent to it",
                            permanent=False,
                        )
                client.login(s.smtp_user, s.smtp_password.get_secret_value())
                client.send_message(message)
        except smtplib.SMTPAuthenticationError as exc:
            raise DeliveryError(f"The mail server rejected the SMTP login ({exc.smtp_code})", permanent=False) from exc
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused) as exc:
            raise DeliveryError(f"The mail server refused the address: {_short(exc)}", permanent=True) from exc
        except smtplib.SMTPResponseException as exc:
            # 5xx replies are final answers; 4xx replies mean "try again later".
            raise DeliveryError(
                f"The mail server answered {exc.smtp_code}: {_short(exc)}", permanent=exc.smtp_code >= 500
            ) from exc
        except (smtplib.SMTPException, OSError) as exc:
            raise DeliveryError(f"Could not reach the mail server ({exc.__class__.__name__})", permanent=False) from exc


def _short(exc: Exception) -> str:
    return str(exc)[:200]


def build_mailer(settings: Settings) -> Mailer:
    if settings.email_mode == "smtp":
        return SmtpMailer(settings)
    return OutboxMailer()
