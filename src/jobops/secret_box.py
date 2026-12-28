"""Encryption for the few secrets that JobOps has to read again: authenticator secrets and
mailbox passwords (JOB-123, JOB-147).

The key is ``JOBOPS_SECRET_KEY``, which is not in the database, so a copy of the database or a
backup does not give them away.
"""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken

from jobops.settings import get_settings


class Unreadable(Exception):
    """The secret was encrypted with another ``JOBOPS_SECRET_KEY``, or there is no key."""


def _box() -> Fernet:
    return Fernet(get_settings().jobops_secret_key.get_secret_value())


def seal(plain: str) -> str:
    return _box().encrypt(plain.encode()).decode()


def unseal(encrypted: str) -> str:
    try:
        return _box().decrypt(encrypted.encode()).decode()
    except (InvalidToken, ValueError) as exc:  # ValueError: the key is empty
        raise Unreadable from exc
