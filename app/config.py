"""Application settings, read from environment variables or the .env file.

Each field matches the variable of the same name in .env (case-insensitive),
for example `company_name` is read from COMPANY_NAME.
"""

from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Admin dashboard
    admin_password: SecretStr = SecretStr("")
    secret_key: SecretStr = SecretStr("")

    # Demo business shown in emails
    company_name: str = "Acme Home Services"
    review_link: str = "https://g.page/r/EXAMPLE/review"

    # Where the app runs
    base_url: str = "http://localhost:8000"
    port: int = 8000

    # Rules
    reminder_after_days: int = 7
    suppression_months: int = 6
    poll_interval_seconds: int = 300
    go_live_date: date | None = None  # empty = the date of the first start

    # QuickBooks: "simulated" needs no account, "sandbox" uses the Intuit sandbox
    qb_mode: Literal["simulated", "sandbox"] = "simulated"
    qb_client_id: str = ""
    qb_client_secret: SecretStr = SecretStr("")
    qb_redirect_uri: str = "http://localhost:8000/qb/callback"

    # Email: "outbox" stores emails for the dashboard, "smtp" really sends them
    email_mode: Literal["outbox", "smtp"] = "outbox"
    smtp_host: str = ""
    smtp_port: int = 2525
    smtp_user: str = ""
    smtp_password: SecretStr = SecretStr("")
    smtp_from: str = ""

    # Not in .env; these have sensible defaults
    email_templates_file: Path = PROJECT_ROOT / "email_templates.toml"
    email_max_attempts: int = 5  # tries per email before giving up
    reminder_max_delay_days: int = 14  # a reminder later than this is cancelled, not sent
    app_name: str = "Review Request System"
    log_level: str = "INFO"
    log_dir: Path = PROJECT_ROOT / "logs"
    database_url: str = "sqlite:///./data/app.db"  # or a Postgres address

    # Hosting (see app/startup_checks.py)
    production: bool = False  # refuse to start with weak settings
    trusted_proxy_hops: int = Field(default=0, ge=0)  # reverse proxies in front of the app
    cron_secret: SecretStr = SecretStr("")  # lets an outside timer call /cron/run

    # Set by Vercel itself; not something to put in .env
    vercel: bool = False
    vercel_project_production_url: str = ""

    @field_validator("go_live_date", mode="before")
    @classmethod
    def _empty_date_means_none(cls, value):
        return None if value in ("", None) else value

    @field_validator("database_url")
    @classmethod
    def _use_the_installed_postgres_driver(cls, value: str) -> str:
        # Hosts hand out "postgres://" or "postgresql://" addresses.
        scheme, separator, rest = value.partition("://")
        if scheme in ("postgres", "postgresql"):
            return f"postgresql+psycopg{separator}{rest}"
        return value

    @model_validator(mode="after")
    def _vercel_defaults(self) -> "Settings":
        """On Vercel, fill in what the platform already knows, unless it was set."""
        if not self.vercel:
            return self
        given = set(self.model_fields_set)
        if "base_url" not in given and self.vercel_project_production_url:
            self.base_url = f"https://{self.vercel_project_production_url}"
        if "qb_redirect_uri" not in given:
            self.qb_redirect_uri = f"{self.base_url.rstrip('/')}/qb/callback"
        if "trusted_proxy_hops" not in given:
            self.trusted_proxy_hops = 1  # Vercel replaces X-Forwarded-For with the visitor's address
        return self

    @property
    def serverless(self) -> bool:
        """No process stays running: no timer of our own, no memory shared, no disk."""
        return self.vercel

    @property
    def smtp_configured(self) -> bool:
        return bool(
            self.smtp_host
            and self.smtp_user
            and self.smtp_password.get_secret_value()
            and self.smtp_from
        )

    @property
    def email_ready(self) -> bool:
        """True when the chosen email mode can actually deliver."""
        return self.email_mode == "outbox" or self.smtp_configured


@lru_cache
def get_settings() -> Settings:
    return Settings()
