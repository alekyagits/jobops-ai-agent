"""The second step of every sign-in: a 6-digit code from an authenticator app (JOB-123).

A password or a Google account is only the first step. ``begin`` remembers it for a few minutes
as a *pending* sign-in, which opens no page. Only ``finish`` or ``connect`` lead to a session.

- The first time, ``connect`` ties an authenticator app to the user: the secret in the QR code
  belongs to that pending sign-in, and counts only after one code from the app.
- Later, ``finish`` takes a code from the app, or a backup code. Each works once.

Codes are the ones of RFC 6238: SHA-1, 6 digits, 30 seconds, which every app knows. Secrets are
encrypted with ``JOBOPS_SECRET_KEY``, so a copy of the database does not give them away.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
from datetime import datetime, timedelta
from urllib.parse import quote

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.credentials import count_try, forget_tries
from jobops.db.models import Authenticator, BackupCode, PendingSignIn, User
from jobops.settings import get_settings

PENDING_LASTS = timedelta(minutes=10)
STEP_S = 30
#: Fewer than for a password: there are only a million codes
CODE_TRIES = 5
BACKUP_CODES = 10
_LETTERS = "abcdefghijkmnpqrstuvwxyz23456789"  # none that look alike


class Unreadable(Exception):
    """The secret was encrypted with another ``JOBOPS_SECRET_KEY``."""


def _hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _box() -> Fernet:
    return Fernet(get_settings().jobops_secret_key.get_secret_value())


def _open(encrypted: str) -> str:
    try:
        return _box().decrypt(encrypted.encode()).decode()
    except InvalidToken as exc:
        raise Unreadable from exc


# --- codes ------------------------------------------------------------------------------


def code_at(secret: str, step: int) -> str:
    """The code an app shows during this 30-second step (RFC 6238)."""
    digest = hmac.digest(base64.b32decode(secret), step.to_bytes(8), "sha1")
    start = digest[-1] & 15
    number = int.from_bytes(digest[start : start + 4]) & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


def step_of(now: datetime) -> int:
    return int(now.timestamp()) // STEP_S


def _matching_step(secret: str, code: str, now: datetime, after: int) -> int | None:
    """The step this code is of. One step early or late is fine, as clocks differ. A step up
    to ``after`` was used already."""
    current = step_of(now)
    for step in (current, current - 1, current + 1):
        if step > after and hmac.compare_digest(code_at(secret, step), code):
            return step
    return None


def _plain(code: str) -> str:
    return re.sub(r"[\s-]", "", code).lower()


def app_link(secret: str, account: str) -> str:
    """What the QR code says to the authenticator app."""
    return f"otpauth://totp/JobOps:{quote(account)}?secret={secret}&issuer=JobOps"


# --- the pending sign-in ----------------------------------------------------------------


def begin(engine: Engine, user_id: int, now: datetime) -> str:
    """Remember that the first step was right; the token for the browser's cookie."""
    token = secrets.token_urlsafe(32)
    with Session(engine) as s:
        s.execute(delete(PendingSignIn).where(PendingSignIn.created_at <= now - PENDING_LASTS))
        new_secret = None
        if s.get(Authenticator, user_id) is None:
            plain = base64.b32encode(secrets.token_bytes(20))
            new_secret = _box().encrypt(plain).decode()
        s.add(
            PendingSignIn(
                token_hash=_hash(token), user_id=user_id, new_secret=new_secret, created_at=now
            )
        )
        s.commit()
    return token


def _find(s: Session, token: str, now: datetime) -> PendingSignIn | None:
    return s.scalars(
        select(PendingSignIn)
        .where(
            PendingSignIn.token_hash == _hash(token),
            PendingSignIn.created_at > now - PENDING_LASTS,
        )
        .with_for_update()  # two clicks at once: only the first finds it
    ).one_or_none()


def look(engine: Engine, token: str, now: datetime) -> tuple[str, str] | None:
    """The account's name for the app and the secret to connect, which is empty when an app is
    connected already. None when there is no such pending sign-in."""
    with Session(engine) as s:
        pending = _find(s, token, now)
        if pending is None:
            return None
        user = s.get_one(User, pending.user_id)
        return user.email or user.name, _open(pending.new_secret) if pending.new_secret else ""


def connect(engine: Engine, token: str, code: str, now: datetime) -> tuple[int, list[str]] | None:
    """Tie the app to the user when the code is right: the user and their backup codes."""
    with Session(engine) as s:
        pending = _find(s, token, now)
        if pending is None or pending.new_secret is None:
            return None
        step = _matching_step(_open(pending.new_secret), _plain(code), now, 0)
        if step is None:
            return None
        user_id = pending.user_id
        added = s.scalar(
            insert(Authenticator)
            .values(user_id=user_id, secret=pending.new_secret, last_step=step, connected_at=now)
            .on_conflict_do_nothing()  # another browser was faster: that app counts
            .returning(Authenticator.user_id)
        )
        s.delete(pending)
        if added is None:
            s.commit()
            return None
        codes = ["".join(secrets.choice(_LETTERS) for _ in range(16)) for _ in range(BACKUP_CODES)]
        s.execute(delete(BackupCode).where(BackupCode.user_id == user_id))
        s.add_all(BackupCode(user_id=user_id, code_hash=_hash(c)) for c in codes)
        s.commit()
    return user_id, ["-".join(re.findall("....", c)) for c in codes]


def _use_code(s: Session, user_id: int, code: str, now: datetime) -> tuple[bool, int | None]:
    """Whether the code is right, which uses it up, and how many backup codes are left if it
    was one."""
    app = s.get(Authenticator, user_id, with_for_update=True)
    if app is None:
        return False, None
    code = _plain(code)
    if re.fullmatch(r"[0-9]{6}", code):
        step = _matching_step(_open(app.secret), code, now, app.last_step)
        if step is None:
            return False, None
        app.last_step = step
        return True, None
    used = s.scalar(
        delete(BackupCode)
        .where(BackupCode.user_id == user_id, BackupCode.code_hash == _hash(code))
        .returning(BackupCode.user_id)
    )
    if used is None:
        return False, None
    return True, s.scalar(select(func.count()).where(BackupCode.user_id == user_id)) or 0


def confirm(engine: Engine, user_id: int, code: str, now: datetime) -> bool:
    """Whether a signed-in user has their authenticator at hand, before something that matters
    (JOB-128). The code is used up. Raises ``TooManyTries``."""
    key = f"code {user_id}"
    count_try(engine, key, now, CODE_TRIES)
    with Session(engine) as s:
        right, _ = _use_code(s, user_id, code, now)
        if right:
            forget_tries(s, key)
        s.commit()
    return right


def finish(engine: Engine, token: str, code: str, now: datetime) -> tuple[int, int | None] | None:
    """The user when the code is right, and how many backup codes are left if it was one.

    Tries are counted for the user, so starting again with the password gives no more of them.
    Raises ``TooManyTries``."""
    with Session(engine) as s:
        pending = _find(s, token, now)
        if pending is None or pending.new_secret is not None:
            return None
        user_id = pending.user_id
    key = f"code {user_id}"
    count_try(engine, key, now, CODE_TRIES)
    with Session(engine) as s:
        pending = _find(s, token, now)
        if pending is None:
            return None
        right, left = _use_code(s, user_id, code, now)
        if not right:
            return None
        s.delete(pending)
        forget_tries(s, key)
        s.commit()
    return user_id, left
