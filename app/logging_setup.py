"""Console and rotating-file logging."""

import logging
from logging.handlers import RotatingFileHandler

from app.config import Settings

_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"


def setup_logging(settings: Settings) -> None:
    root = logging.getLogger()
    root.setLevel(settings.log_level.upper())

    # Replace our own handlers on repeat calls (tests, reloads) instead of stacking them.
    for handler in list(root.handlers):
        if getattr(handler, "_review_app", False):
            root.removeHandler(handler)
            handler.close()

    settings.log_dir.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [
        logging.StreamHandler(),
        RotatingFileHandler(
            settings.log_dir / "app.log",
            maxBytes=1_000_000,
            backupCount=3,
            encoding="utf-8",
        ),
    ]
    for handler in handlers:
        handler.setFormatter(logging.Formatter(_FORMAT))
        handler._review_app = True  # type: ignore[attr-defined]
        root.addHandler(handler)
