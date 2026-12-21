"""Decide whether an email address is usable before we try to send to it.

This is a format check, not proof that the mailbox exists. It is deliberately
strict about the common mistakes (missing @, spaces, no domain dot) and
accepts ordinary addresses. Non-English (internationalised) addresses are
rejected, which is acceptable for this MVP.
"""

import re
from dataclasses import dataclass

_LOCAL = re.compile(r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~.-]+$")
_LABEL = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


@dataclass(frozen=True)
class EmailCheck:
    valid: bool
    normalized: str | None  # lower-cased address, only when valid
    reason: str | None  # why it was rejected, only when invalid
    code: str  # "ok", "no_email" or "invalid_email"


def check_email(raw: str | None) -> EmailCheck:
    if raw is None or not raw.strip():
        return EmailCheck(False, None, "No email address on file", "no_email")

    value = raw.strip()
    if _is_valid(value):
        return EmailCheck(True, value.lower(), None, "ok")
    return EmailCheck(False, None, f"Invalid email address: {value[:80]!r}", "invalid_email")


def _is_valid(value: str) -> bool:
    if len(value) > 254 or value.count("@") != 1:
        return False
    local, domain = value.split("@")
    if not local or len(local) > 64 or not _LOCAL.match(local):
        return False
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    labels = domain.split(".")
    if len(labels) < 2 or not all(_LABEL.match(label) for label in labels):
        return False
    top = labels[-1]
    return len(top) >= 2 and not top.isdigit()
