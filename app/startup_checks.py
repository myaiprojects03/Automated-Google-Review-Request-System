"""Stops the app from starting with settings that are unsafe on a public server.

The checks apply when BASE_URL is a public address, when PRODUCTION=true (which
the Docker image sets), or on Vercel. A normal local run is left alone.
"""

from urllib.parse import urlparse

from app.config import Settings

MIN_PASSWORD_LENGTH = 12
MIN_SECRET_KEY_LENGTH = 32
MIN_CRON_SECRET_LENGTH = 16
_EXAMPLE_PREFIX = "change-me"  # the placeholders in .env.example


def is_public(settings: Settings) -> bool:
    host = (urlparse(settings.base_url).hostname or "").lower()
    return not (host in {"localhost", "127.0.0.1", "::1"} or host.endswith((".localhost", ".test")))


def _weak(value: str, minimum: int) -> bool:
    return len(value) < minimum or value.lower().startswith(_EXAMPLE_PREFIX)


def problems(settings: Settings) -> list[str]:
    """Reasons to refuse to start. Never includes a secret value."""
    public = is_public(settings)
    if not (public or settings.production or settings.serverless):
        return []

    found = []
    if _weak(settings.admin_password.get_secret_value(), MIN_PASSWORD_LENGTH):
        found.append(
            f"ADMIN_PASSWORD must be at least {MIN_PASSWORD_LENGTH} characters and not the example value"
        )
    if _weak(settings.secret_key.get_secret_value(), MIN_SECRET_KEY_LENGTH):
        found.append(
            f"SECRET_KEY must be at least {MIN_SECRET_KEY_LENGTH} random characters and not the example value"
        )
    if settings.serverless:
        if not settings.database_url.startswith("postgresql"):
            found.append("DATABASE_URL must be a Postgres address: a SQLite file is not kept on this host")
        if _weak(settings.cron_secret.get_secret_value(), MIN_CRON_SECRET_LENGTH):
            found.append(
                f"CRON_SECRET must be at least {MIN_CRON_SECRET_LENGTH} random characters; "
                "without it reminders never run"
            )
        if not public:
            found.append("BASE_URL must be the public address of the app")
    if public:
        base = settings.base_url.rstrip("/").lower()
        if not base.startswith("https://"):
            found.append("BASE_URL must start with https:// on a public address")
        if settings.qb_mode == "sandbox" and not settings.qb_redirect_uri.lower().startswith(base + "/"):
            found.append("QB_REDIRECT_URI must be on the same address as BASE_URL")
    return found


def warnings(settings: Settings) -> list[str]:
    """Worth fixing, but not a reason to stop."""
    found = []
    if settings.production and not is_public(settings):
        found.append("BASE_URL is a local address, so unsubscribe links in emails will not work for customers")
    if settings.email_mode == "smtp" and "EXAMPLE" in settings.review_link:
        found.append("REVIEW_LINK is still the placeholder")
    if not settings.email_ready:
        found.append("EMAIL_MODE is smtp but the SMTP settings are incomplete")
    return found
