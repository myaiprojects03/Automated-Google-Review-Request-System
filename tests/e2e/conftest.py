import pytest
from pydantic import SecretStr

from app import emails as emails_module
from tests.e2e.smtp_server import PASSWORD, USER, SmtpServer
from tests.e2e.support import Inbox, World

REVIEW_LINK = "https://g.page/r/TEST-ACME/review"


@pytest.fixture
def make_world(settings, monkeypatch):
    """Build a running system. Extra keyword arguments change the settings.

    With no `mailer` given, emails go to a recording Inbox (world.inbox).
    Pass `mailer=None` explicitly through smtp settings to use the real SMTP path.
    """
    worlds: list[World] = []

    def build(use_inbox: bool = True, background_jobs: bool = False, **overrides) -> World:
        changed = settings.model_copy(update={"review_link": REVIEW_LINK, "company_name": "Acme Home Services", **overrides})
        inbox = Inbox() if use_inbox else None
        if inbox:
            monkeypatch.setattr(emails_module, "build_mailer", lambda _settings: inbox)
        world = World(changed, inbox, start_background_jobs=background_jobs)
        worlds.append(world)
        return world

    yield build
    for world in worlds:
        world.close()


@pytest.fixture
def world(make_world):
    """The system with the default rules and a recording mail server."""
    return make_world()


@pytest.fixture
def smtp_server():
    server = SmtpServer().start()
    yield server
    server.stop()


@pytest.fixture
def smtp_world(make_world, smtp_server):
    """The system sending through the real SmtpMailer to a local test mail server."""
    world = make_world(
        use_inbox=False,
        email_mode="smtp",
        smtp_host="127.0.0.1",
        smtp_port=smtp_server.port,
        smtp_user=USER,
        smtp_password=SecretStr(PASSWORD),
        smtp_from="reviews@acme.test",
    )
    world.smtp = smtp_server
    return world
