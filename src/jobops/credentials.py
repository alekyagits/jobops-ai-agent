"""Accounts with an email address and a password (JOB-122, ADR 0013).

1. ``sign_up`` keeps the new password's hash with a one-time link, and gives the email with
   that link. The account is not open yet. Someone who has none asks (``jobops.joining``).
2. ``activate`` needs the link and the same password again. The link proves the address, and
   the password that this person asked for the link: otherwise someone could sign up with
   another person's address, and that person's click would open it for them.
3. ``sign_in`` checks the password. ``forgot`` and ``reset`` replace it by another link.

The pages say the same to everyone, and unknown
addresses take as long, so nobody can find out who has an account.

Tries are counted for each address before the password is checked. After ``TRIES`` of them the
address has to wait, also with the right password. Google and a reset link still work then.
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta

from sqlalchemy import Engine, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import EmailLink, PendingSignIn, SignInTry, User, UserPassword, UserSession
from jobops.outbox import Mail
from jobops.passwords import hash_password, is_password

LINK_LASTS = timedelta(minutes=30)
#: Emails to one address in an hour, so that nobody can flood an inbox
LINKS_PER_HOUR = 5
TRIES = 10
TRIES_WITHIN = timedelta(minutes=15)

ACTIVATE, RESET = "activate", "reset"


class TooManyTries(Exception):
    """This address has to wait before the next try."""


def hash_of(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _clean(email: str) -> str:
    return email.strip().lower()


def count_try(engine: Engine, key: str, now: datetime, limit: int = TRIES) -> None:
    """Count this try, or refuse it. Counted first, so that parallel ones do not slip by."""
    with Session(engine) as s:
        s.execute(delete(SignInTry).where(SignInTry.tried_at <= now - TRIES_WITHIN))
        s.add(SignInTry(key=hash_of(key), tried_at=now))
        s.flush()
        tries = s.scalar(select(func.count()).where(SignInTry.key == hash_of(key))) or 0
        s.commit()
    if tries > limit:
        raise TooManyTries


def forget_tries(s: Session, key: str) -> None:
    s.execute(delete(SignInTry).where(SignInTry.key == hash_of(key)))


def _new_link(
    s: Session, user_id: int, purpose: str, now: datetime, password_hash: str | None = None
) -> str | None:
    """A token for one link, or None when this user got enough emails for now."""
    s.execute(delete(EmailLink).where(EmailLink.created_at <= now - timedelta(hours=1)))
    sent = s.scalar(select(func.count()).where(EmailLink.user_id == user_id)) or 0
    if sent >= LINKS_PER_HOUR:
        return None
    token = secrets.token_urlsafe(32)
    s.add(
        EmailLink(
            token_hash=hash_of(token),
            user_id=user_id,
            purpose=purpose,
            password_hash=password_hash,
            created_at=now,
        )
    )
    return token


def _find_link(s: Session, token: str, purpose: str, now: datetime) -> EmailLink | None:
    return s.scalars(
        select(EmailLink)
        .where(
            EmailLink.token_hash == hash_of(token),
            EmailLink.purpose == purpose,
            EmailLink.created_at > now - LINK_LASTS,
        )
        .with_for_update()  # two clicks at once: only the first finds it
    ).one_or_none()


def link_works(engine: Engine, token: str, purpose: str, now: datetime) -> bool:
    with Session(engine) as s:
        return _find_link(s, token, purpose, now) is not None


def _set_password(s: Session, user_id: int, password_hash: str, now: datetime) -> None:
    """The new password. Every link, and every session of the user, ends."""
    values = {"password_hash": password_hash, "changed_at": now}
    s.execute(
        insert(UserPassword)
        .values(user_id=user_id, **values)
        .on_conflict_do_update(index_elements=[UserPassword.user_id], set_=values)
    )
    s.execute(delete(EmailLink).where(EmailLink.user_id == user_id))
    s.execute(delete(UserSession).where(UserSession.user_id == user_id))
    s.execute(delete(PendingSignIn).where(PendingSignIn.user_id == user_id))


def _account(s: Session, email: str) -> tuple[int, str | None] | None:
    """The user invited with this address, and the hash of their password if they have one."""
    row = s.execute(
        select(User.id, UserPassword.password_hash)
        .outerjoin(UserPassword, UserPassword.user_id == User.id)
        .where(User.email == _clean(email), User.closed_at.is_(None))
    ).one_or_none()
    return None if row is None else (row[0], row[1])


def has_account(engine: Engine, email: str) -> bool:
    with Session(engine) as s:
        return _account(s, email) is not None


FOOTER = "\nIf you did not ask for this, ignore this email. Nothing changes.\n"


def sign_up(
    engine: Engine, email: str, password_hash: str, address: str, now: datetime
) -> Mail | None:
    """The email to send, if any. ``address`` is where the link leads, without the token."""
    with Session(engine) as s:
        account = _account(s, email)
        if account is None:
            return None
        user_id, existing = account
        if existing is not None:
            return _have_one(s, user_id, email, now)
        token = _new_link(s, user_id, ACTIVATE, now, password_hash)
        if token is None:
            return None
        s.commit()
    return Mail(
        _clean(email),
        "Activate your JobOps account",
        "Open this link to activate your account. It works once, for 30 minutes, and asks for\n"
        f"the password you chose:\n\n{address}?token={token}\n{FOOTER}",
    )


def _have_one(s: Session, user_id: int, email: str, now: datetime) -> Mail | None:
    """For someone who signs up again. The link counts towards the limit but is not sent."""
    if _new_link(s, user_id, RESET, now) is None:
        return None
    s.commit()
    return Mail(
        _clean(email),
        "You already have a JobOps account",
        "Someone signed up with your address, but you have an account already. Sign in with\n"
        f'your password, or use "Forgot your password?" on the sign-in page.\n{FOOTER}',
    )


def activate(engine: Engine, token: str, password: str, now: datetime) -> int | None:
    """The user whose account is open now, or None when the link or password is wrong."""
    count_try(engine, f"link {token}", now)
    with Session(engine) as s:
        link = _find_link(s, token, ACTIVATE, now)
        if not is_password(password, link.password_hash if link else None) or link is None:
            return None
        user_id = link.user_id
        _set_password(s, user_id, link.password_hash or "", now)
        forget_tries(s, f"link {token}")
        s.commit()
        return user_id


def sign_in(engine: Engine, email: str, password: str, now: datetime) -> int | None:
    """The user, or None when the address or the password is wrong."""
    key = f"email {_clean(email)}"
    count_try(engine, key, now)
    with Session(engine) as s:
        account = _account(s, email)
    if not is_password(password, account[1] if account else None) or account is None:
        return None
    with Session(engine) as s:
        forget_tries(s, key)
        s.commit()
    return account[0]


def forgot(engine: Engine, email: str, address: str, now: datetime) -> Mail | None:
    """The email with a reset link, if this address has a password."""
    with Session(engine) as s:
        account = _account(s, email)
        if account is None or account[1] is None:
            return None
        token = _new_link(s, account[0], RESET, now)
        if token is None:
            return None
        s.commit()
    return Mail(
        _clean(email),
        "Set a new JobOps password",
        "Open this link to set a new password. It works once, for 30 minutes:\n\n"
        f"{address}?token={token}\n{FOOTER}",
    )


def address_of(engine: Engine, token: str, purpose: str, now: datetime) -> str | None:
    """Whose link this is, to check a new password against the address."""
    with Session(engine) as s:
        link = _find_link(s, token, purpose, now)
        return None if link is None else s.scalar(select(User.email).where(User.id == link.user_id))


def reset(engine: Engine, token: str, password: str, now: datetime) -> Mail | None:
    """Set the new password; gives the email that says so, or None when the link is over."""
    password_hash = hash_password(password)
    with Session(engine) as s:
        link = _find_link(s, token, RESET, now)
        if link is None:
            return None
        email = s.scalar(select(User.email).where(User.id == link.user_id)) or ""
        _set_password(s, link.user_id, password_hash, now)
        forget_tries(s, f"email {email}")
        s.commit()
    return Mail(
        email,
        "Your JobOps password was changed",
        "Your password was changed, and you are signed out everywhere.\n\nIf this was not you, "
        'someone can read your email. Change its password first, then use\n"Forgot your '
        'password?" on the JobOps sign-in page.\n',
    )
