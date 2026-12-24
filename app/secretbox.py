"""Encrypts values before they are stored in the database.

Used for the QuickBooks tokens, so that a copy of the database file on its own
does not give access to the QuickBooks company. The key is derived from
SECRET_KEY. Changing SECRET_KEY makes stored values unreadable, and QuickBooks
then has to be connected again.
"""

import base64
import hashlib
import hmac

from cryptography.fernet import Fernet, InvalidToken

PREFIX = "enc1:"  # marks a value as encrypted, and how


class Unreadable(Exception):
    """A stored value cannot be decrypted with the current SECRET_KEY."""


def _fernet(secret_key: str) -> Fernet:
    key = hmac.new(secret_key.encode(), b"stored-values:v1", hashlib.sha256).digest()
    return Fernet(base64.urlsafe_b64encode(key))


def is_sealed(stored: str) -> bool:
    return stored.startswith(PREFIX)


def seal(secret_key: str, value: str) -> str:
    """Encrypt a value for storage. SECRET_KEY must not be empty."""
    if not secret_key:
        raise ValueError("SECRET_KEY is empty")
    return PREFIX + _fernet(secret_key).encrypt(value.encode()).decode()


def unseal(secret_key: str, stored: str) -> str:
    """The original value. Values saved before encryption was added come back as they are."""
    if not is_sealed(stored):
        return stored
    if not secret_key:
        raise Unreadable("SECRET_KEY is empty")
    try:
        return _fernet(secret_key).decrypt(stored[len(PREFIX) :].encode()).decode()
    except InvalidToken as exc:
        raise Unreadable("SECRET_KEY has changed") from exc
