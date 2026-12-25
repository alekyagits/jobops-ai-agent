"""JobOps passwords: which ones are good enough, and how they are stored (JOB-122).

A password is stored as a scrypt hash with its own salt. Scrypt is slow and needs memory on
purpose (about half a second and 32 MB), so a stolen database is expensive to guess from. The
settings are in the hash, so they can be raised later without breaking old ones.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import threading
import unicodedata

SHORTEST, LONGEST = 12, 128
N, R, P = 2**15, 8, 3  # a setting OWASP recommends
_MEMORY = 64 * 1024 * 1024
#: At most this many at once, so that many sign-ins together cannot use up the memory.
_slots = threading.BoundedSemaphore(4)

#: What common passwords are made of; a password needs more than these.
COMMON = (
    "password", "passwort", "qwertyuiop", "qwerty", "asdfghjkl", "asdf", "zxcvbnm", "zxcv",
    "letmein", "welcome", "iloveyou", "admin", "administrator", "login", "changeme", "secret",
    "football", "baseball", "monkey", "dragon", "sunshine", "princess", "master", "superman",
    "google", "gmail", "jobops", "india", "abcdefghijkl", "abcdef", "abcd", "abc",
    "1234567890", "0123456789", "123456789", "12345678", "1234567", "123456", "12345", "1234",
    "123", "987654321", "87654321", "654321", "4321", "321",
)  # fmt: skip
_LOOKALIKES = str.maketrans("@$!", "asi")


def normal(password: str) -> str:
    """The same characters, however the keyboard wrote them."""
    return unicodedata.normalize("NFKC", password)


def problem_with(password: str, email: str) -> str:
    """Why this password will not do, or an empty text."""
    password = normal(password)
    if len(password) < SHORTEST:
        return f"Use at least {SHORTEST} characters. A few words together work well."
    if len(password) > LONGEST:
        return f"Use at most {LONGEST} characters."
    rest = password.lower().translate(_LOOKALIKES)
    for part in (email.lower(), email.lower().partition("@")[0], *COMMON):
        if len(part) >= 3:
            rest = rest.replace(part.translate(_LOOKALIKES), "")
    rest = re.sub(r"(19|20)\d\d", "", rest)  # a year
    if len(set(rest)) < 5:
        return "This password is easy to guess. A few unrelated words together work well."
    return ""


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, N, R, P)
    return f"scrypt${N}${R}${P}${_text(salt)}${_text(digest)}"


def is_password(password: str, stored: str | None) -> bool:
    """Whether it is the one. Without a stored hash it takes as long and is never right, so
    the time does not tell whether there is an account."""
    _, n, r, p, salt, digest = (stored or _NOBODY).split("$")
    found = _scrypt(password, base64.b64decode(salt), int(n), int(r), int(p))
    return hmac.compare_digest(found, base64.b64decode(digest)) and stored is not None


def _text(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    with _slots:
        return hashlib.scrypt(
            normal(password).encode(), salt=salt, n=n, r=r, p=p, maxmem=_MEMORY, dklen=32
        )


_NOBODY = f"scrypt${N}${R}${P}${_text(bytes(16))}${_text(bytes(32))}"
