"""Requests to join JobOps (JOB-128, ADR 0017).

Anyone may ask; nobody gets in before the admin says yes. Someone without an account signs up
like everybody else, but what they typed is kept as a *request*, apart from the accounts, so
that no sign-in, page or key can take it for one.

1. ``sign_up`` sends a link to the address; ``prove`` needs it and the password again. Someone
   who comes with Google has proven the address already (``ask_with_google``).
2. Only then does the admin see the request, and accepts or refuses it. Accepting makes the
   account, or opens the closed one of the same address again, with everything in it.

A request nobody answers goes after 30 days (``jobops.retention``). Limits keep a flood out:
links for one address, links to strangers altogether, and requests that wait. People with an
account do not notice them.
"""

from __future__ import annotations

import logging
import re
import secrets
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Engine, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops import credentials
from jobops.accounts import NAME, AccountError, GoogleAccount, note
from jobops.credentials import FOOTER, LINK_LASTS, TooManyTries, count_try, hash_of
from jobops.db.models import AccessRequest, User, UserPassword
from jobops.outbox import Mail
from jobops.passwords import hash_password, is_password
from jobops.retention import KEPT_FOR
from jobops.settings import get_settings

log = logging.getLogger(__name__)

#: Within 15 minutes: emails to one stranger, and to all of them together
LINKS_EACH, LINKS_ALL = 3, 20
#: Proven requests that wait for the admin
MOST_WAITING = 100


@dataclass(frozen=True)
class Waiting:
    """A request the admin can answer."""

    id: int
    email: str
    proven_at: datetime
    with_google: bool
    name: str  # a free one, or the name of their closed account
    #: The data of their closed account is kept until then; None without one
    kept_until: datetime | None


@dataclass(frozen=True)
class Accepted:
    name: str
    email: str
    is_back: bool


def _links_all(engine: Engine, email: str, now: datetime) -> bool:
    try:
        count_try(engine, f"join {email}", now, LINKS_EACH)
        count_try(engine, "join", now, LINKS_ALL)
    except TooManyTries:
        log.warning("a request to join was dropped: too many at the moment")
        return False
    return True


def _is_full(s: Session) -> bool:
    waiting = s.scalar(select(func.count()).where(AccessRequest.proven_at.is_not(None))) or 0
    if waiting >= MOST_WAITING:
        log.warning("a request to join was dropped: too many are waiting")
    return waiting >= MOST_WAITING


# --- asking -----------------------------------------------------------------------------


def sign_up(engine: Engine, email: str, password: str, address: str, now: datetime) -> Mail | None:
    """The email to send, if any: to someone invited, or to a stranger who may ask."""
    email = email.strip().lower()
    password_hash = hash_password(password)  # first, so that it takes as long for everyone
    if credentials.has_account(engine, email):
        return credentials.sign_up(engine, email, password_hash, address, now)
    if not get_settings().jobops_open_sign_up or not _links_all(engine, email, now):
        return None
    token = secrets.token_urlsafe(32)
    with Session(engine) as s:
        s.execute(
            delete(AccessRequest).where(
                AccessRequest.proven_at.is_(None), AccessRequest.created_at <= now - LINK_LASTS
            )
        )
        s.commit()
        if s.scalar(
            select(AccessRequest.id).where(
                AccessRequest.email == email, AccessRequest.proven_at.is_not(None)
            )
        ):
            return Mail(
                email,
                "Your JobOps request is waiting",
                "You asked for a JobOps account already. You get an email once it is accepted.\n"
                + FOOTER,
            )
        if _is_full(s):
            return None
        s.add(
            AccessRequest(
                email=email, password_hash=password_hash, token_hash=hash_of(token), created_at=now
            )
        )
        s.commit()
    return Mail(
        email,
        "Confirm your address for JobOps",
        "Open this link to ask for a JobOps account. It works once, for 30 minutes, and asks for\n"
        f"the password you chose:\n\n{address}?token={token}\n{FOOTER}",
    )


def _find(s: Session, token: str, now: datetime) -> AccessRequest | None:
    return s.scalars(
        select(AccessRequest)
        .where(
            AccessRequest.token_hash == hash_of(token),
            AccessRequest.proven_at.is_(None),
            AccessRequest.created_at > now - LINK_LASTS,
        )
        .with_for_update()
    ).one_or_none()


def link_works(engine: Engine, token: str, now: datetime) -> bool:
    with Session(engine) as s:
        return _find(s, token, now) is not None


def prove(engine: Engine, token: str, password: str, now: datetime) -> bool:
    """The link and its password are right: the admin sees the request from now on."""
    count_try(engine, f"link {token}", now)
    with Session(engine) as s:
        request = _find(s, token, now)
        if not is_password(password, request.password_hash if request else None) or not request:
            return False
        s.execute(
            delete(AccessRequest).where(
                AccessRequest.email == request.email, AccessRequest.id != request.id
            )
        )
        request.proven_at, request.token_hash = now, None
        s.commit()
    return True


def ask_with_google(engine: Engine, account: GoogleAccount, now: datetime) -> bool:
    """Keep a request for this Google account. False when there cannot be one."""
    email = account.email.lower()
    if not get_settings().jobops_open_sign_up or not account.by_google:
        return False
    if credentials.has_account(engine, email):  # tied to another Google account
        return False
    with Session(engine) as s:
        known = s.scalars(
            select(AccessRequest).where(
                AccessRequest.email == email, AccessRequest.proven_at.is_not(None)
            )
        ).one_or_none()
        if known is not None:
            known.google_sub = account.sub
        elif _is_full(s):
            return False
        else:
            s.execute(
                insert(AccessRequest)
                .values(email=email, google_sub=account.sub, created_at=now, proven_at=now)
                .on_conflict_do_nothing()  # two clicks at once
            )
        s.commit()
    return True


# --- the admin's answer -----------------------------------------------------------------


def waiting(engine: Engine) -> list[Waiting]:
    """The requests with a proven address, oldest first."""
    with Session(engine) as s:
        rows = s.execute(
            select(AccessRequest, User.name, User.closed_at)
            .outerjoin(User, User.email == AccessRequest.email)
            .where(AccessRequest.proven_at.is_not(None))
            .order_by(AccessRequest.proven_at, AccessRequest.id)
        ).all()
        names = set(s.scalars(select(User.name)))
    found: list[Waiting] = []
    for request, name, closed_at in rows:
        if not name:
            name = free_name(request.email, names)
            names.add(name)
        found.append(
            Waiting(
                request.id,
                request.email,
                request.proven_at or request.created_at,
                request.google_sub is not None,
                name,
                closed_at + KEPT_FOR if closed_at else None,
            )
        )
    return found


def free_name(email: str, taken: set[str]) -> str:
    """``Bela.Example@example.com`` -> ``bela-example``, or ``bela-example-2``."""
    plain = re.sub(r"[^a-z0-9]+", "-", email.lower().partition("@")[0]).strip("-")[:30] or "user"
    plain = plain.rstrip("-")
    name, number = plain, 2
    while name in taken:
        name, number = f"{plain}-{number}", number + 1
    return name


def accept(engine: Engine, request_id: int, name: str, by: str, now: datetime) -> Accepted:
    """Make the account, or open the closed one of this address again."""
    with Session(engine) as s:
        # Deleting takes the request: of two clicks at once, one finds nothing
        row = s.execute(
            delete(AccessRequest)
            .where(AccessRequest.id == request_id, AccessRequest.proven_at.is_not(None))
            .returning(AccessRequest.email, AccessRequest.password_hash, AccessRequest.google_sub)
        ).one_or_none()
        if row is None:
            raise AccountError("This request was answered already.")
        email, password_hash, google_sub = row
        if google_sub and s.scalar(select(User.id).where(User.google_sub == google_sub)):
            raise AccountError("This Google account belongs to another user.")
        user = s.scalars(select(User).where(User.email == email)).one_or_none()
        if user is not None and user.closed_at is None:
            raise AccountError(f"This address already signs in as {user.name!r}.")
        if user is not None:
            user.closed_at, user.google_sub = None, google_sub
            user_id, name = user.id, user.name
        else:
            if not NAME.fullmatch(name):
                raise AccountError("A name has lowercase letters, digits and dashes only.")
            if s.scalar(select(User.id).where(User.name == name)):
                raise AccountError(f"The name {name!r} is taken.")
            user_id = s.scalars(
                insert(User)
                .values(name=name, email=email, google_sub=google_sub)
                .returning(User.id)
            ).one()
        if password_hash:
            s.execute(
                insert(UserPassword).values(
                    user_id=user_id, password_hash=password_hash, changed_at=now
                )
            )
        note(s, by, "reopened the account" if user else "accepted the request", name, now)
        s.commit()
    return Accepted(name, email, user is not None)


def refuse(engine: Engine, request_id: int, by: str, now: datetime) -> None:
    """The address may ask again. The record does not keep it."""
    with Session(engine) as s:
        gone = s.scalar(
            delete(AccessRequest)
            .where(AccessRequest.id == request_id, AccessRequest.proven_at.is_not(None))
            .returning(AccessRequest.id)
        )
        if gone is None:
            raise AccountError("This request was answered already.")
        note(s, by, "refused a request", "someone new", now)
        s.commit()
