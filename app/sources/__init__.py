"""Chooses the invoice source from QB_MODE."""

import httpx
from sqlalchemy.orm import Session, sessionmaker

from app.config import Settings
from app.sources.base import InvoiceSource
from app.sources.quickbooks import QuickBooksAuth, QuickBooksSource
from app.sources.simulated import SimulatedSource


def build_source(
    settings: Settings,
    session_factory: sessionmaker[Session],
    http_client: httpx.Client | None = None,
) -> tuple[InvoiceSource, QuickBooksAuth | None]:
    """Returns the source and, in sandbox mode, the QuickBooks sign-in helper."""
    if settings.qb_mode == "simulated":
        return SimulatedSource(session_factory), None
    auth = QuickBooksAuth(settings, session_factory, http=http_client)
    return QuickBooksSource(auth, http=http_client), auth
