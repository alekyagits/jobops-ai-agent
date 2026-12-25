"""Who may sign in, who is signed in, and the key of each user's agent (JOB-101).

- An **invite** is a user with an email address. The first sign-in with a Google account of
  that address ties the user to the account's permanent id. From then on only the id counts,
  so an address that Google gives to someone else later opens nothing.
- A **session** is a random token in a cookie. It ends after ``IDLE`` without a visit, after
  ``LONGEST`` in any case, and at once when the person signs out.
- An **agent key** lets one agent work for one user. There is one per user; a new one
  replaces it.

The database keeps only a hash of tokens and keys, so nobody can sign in with a copy of it.
They are long and random, so a plain SHA-256 is enough: there is nothing to guess.

Command line (``make users``, ``make invite``, ``make sign-out``, ``make uninvite``,
``make new-phone``, ``make agent-key``)::

    python -m jobops.accounts list
    python -m jobops.accounts invite NAME EMAIL
"""

from __future__ import annotations

import argparse
import hashlib
import re
import secrets
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, delete, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db import make_engine
from jobops.db.models import (
    AgentKey,
    Authenticator,
    BackupCode,
    EmailLink,
    PendingSignIn,
    User,
    UserPassword,
    UserSession,
)

IDLE = timedelta(days=7)
LONGEST = timedelta(days=30)
#: How exact ``last_seen_at`` is, so that not every click writes to the database.
SEEN_EVERY = timedelta(hours=1)
NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s]{1,189}")


class AccountError(ValueError):
    """What the person typed cannot be done; the text says why."""


@dataclass(frozen=True)
class GoogleAccount:
    """What Google says about the person, already checked (``jobops.web.google``)."""

    sub: str
    email: str
    #: Google itself hands out this address: Gmail, or a company's own Google account.
    #: Any other was checked once, and may belong to someone else by now.
    by_google: bool


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


# --- signing in -------------------------------------------------------------------------


def find_invited(engine: Engine, account: GoogleAccount) -> int | None:
    """The user this Google account signs in, or None when nobody invited it."""
    with Session(engine) as s:
        user_id = s.scalar(select(User.id).where(User.google_sub == account.sub))
        if user_id is None and account.by_google:
            user_id = s.scalar(
                update(User)
                .where(User.email == account.email.lower(), User.google_sub.is_(None))
                .values(google_sub=account.sub)
                .returning(User.id)
            )
            s.commit()
        return user_id


def start_session(engine: Engine, user_id: int, now: datetime, old: str = "") -> str:
    """A new session token for the cookie. The browser's ``old`` session ends with it."""
    token = secrets.token_urlsafe(32)
    with Session(engine) as s:
        s.execute(
            delete(UserSession).where(
                or_(
                    UserSession.token_hash == _hash(old),
                    UserSession.last_seen_at <= now - IDLE,
                    UserSession.created_at <= now - LONGEST,
                )
            )
        )
        s.add(
            UserSession(token_hash=_hash(token), user_id=user_id, created_at=now, last_seen_at=now)
        )
        s.commit()
    return token


def find_session(engine: Engine, token: str, now: datetime) -> tuple[int, str] | None:
    """The id and name of the user signed in with this token, or None."""
    if not token:
        return None
    with Session(engine) as s:
        row = s.execute(
            select(UserSession, User.name)
            .join(User, User.id == UserSession.user_id)
            .where(
                UserSession.token_hash == _hash(token),
                UserSession.last_seen_at > now - IDLE,
                UserSession.created_at > now - LONGEST,
            )
        ).one_or_none()
        if row is None:
            return None
        session, name = row
        user_id = session.user_id
        if session.last_seen_at <= now - SEEN_EVERY:
            # An update, not a changed object: it is fine if a sign-out was faster
            s.execute(
                update(UserSession)
                .where(UserSession.token_hash == _hash(token))
                .values(last_seen_at=now)
            )
            s.commit()
        return user_id, name


def end_session(engine: Engine, token: str) -> None:
    with Session(engine) as s:
        s.execute(delete(UserSession).where(UserSession.token_hash == _hash(token)))
        s.commit()


# --- agent keys -------------------------------------------------------------------------


def find_key(engine: Engine, key: str) -> int | None:
    """The user whose agent has this key, or None."""
    with Session(engine) as s:
        return s.scalar(select(AgentKey.user_id).where(AgentKey.token_hash == _hash(key)))


def new_key(engine: Engine, name: str) -> str:
    """A key for this user's agent. An earlier one stops working."""
    key = secrets.token_urlsafe(32)
    with Session(engine) as s:
        values = {"token_hash": _hash(key), "created_at": func.now()}
        s.execute(
            insert(AgentKey)
            .values(user_id=_user(s, name).id, **values)
            .on_conflict_do_update(index_elements=[AgentKey.user_id], set_=values)
        )
        s.commit()
    return key


def cancel_key(engine: Engine, name: str) -> bool:
    """False when there was none."""
    with Session(engine) as s:
        user_id = _user(s, name).id
        gone = s.scalars(
            delete(AgentKey).where(AgentKey.user_id == user_id).returning(AgentKey.user_id)
        ).all()
        s.commit()
        return bool(gone)


# --- users ------------------------------------------------------------------------------


def _user(s: Session, name: str) -> User:
    user = s.scalars(select(User).where(User.name == name)).one_or_none()
    if user is None:
        known = ", ".join(s.scalars(select(User.name).order_by(User.id)))
        raise AccountError(f"no such user: {name!r}; there is {known}")
    return user


def _lock(s: Session, user_id: int) -> None:
    """End their sessions, password, links and authenticator."""
    for table in (UserPassword, EmailLink):
        s.execute(delete(table).where(table.user_id == user_id))
    _forget_app(s, user_id)


def _forget_app(s: Session, user_id: int) -> None:
    for table in (UserSession, PendingSignIn, Authenticator, BackupCode):
        s.execute(delete(table).where(table.user_id == user_id))


def reset_authenticator(engine: Engine, name: str) -> bool:
    """For a user without phone and backup codes: the next sign-in connects a new app. They
    are signed out everywhere. False when no app was connected."""
    with Session(engine) as s:
        user_id = _user(s, name).id
        had = s.get(Authenticator, user_id) is not None
        _forget_app(s, user_id)
        s.commit()
    return had


def invite(engine: Engine, name: str, email: str) -> bool:
    """Let this address sign up and sign in as ``name``. True when the user is new.

    Another address than before signs the user out, and forgets the Google account and the
    password."""
    email = email.strip().lower()
    if not NAME.fullmatch(name):
        raise AccountError("NAME must be lowercase letters, digits and dashes, such as bela")
    if not EMAIL.fullmatch(email):
        raise AccountError("EMAIL must be an email address")
    with Session(engine) as s:
        taken = s.scalar(select(User.name).where(User.email == email, User.name != name))
        if taken is not None:
            raise AccountError(f"this address already signs in as {taken!r}")
        user = s.scalars(select(User).where(User.name == name)).one_or_none()
        new = user is None
        if user is None:
            s.add(User(name=name, email=email))
        elif user.email != email:
            user.email, user.google_sub = email, None
            _lock(s, user.id)
        s.commit()
    return new


def sign_out(engine: Engine, name: str) -> int:
    """End every session of this user, on all devices; how many there were."""
    with Session(engine) as s:
        user_id = _user(s, name).id
        s.execute(delete(PendingSignIn).where(PendingSignIn.user_id == user_id))
        ended = s.scalars(
            delete(UserSession)
            .where(UserSession.user_id == user_id)
            .returning(UserSession.token_hash)
        ).all()
        s.commit()
    return len(ended)


def uninvite(engine: Engine, name: str) -> None:
    """No more sign-in and no agent key. The user's data stays."""
    with Session(engine) as s:
        user = _user(s, name)
        user.email = user.google_sub = None
        _lock(s, user.id)
        s.execute(delete(AgentKey).where(AgentKey.user_id == user.id))
        s.commit()


def overview(engine: Engine, now: datetime) -> list[str]:
    with Session(engine) as s:
        live = (
            select(func.count())
            .where(
                UserSession.user_id == User.id,
                UserSession.last_seen_at > now - IDLE,
                UserSession.created_at > now - LONGEST,
            )
            .scalar_subquery()
        )
        rows = s.execute(
            select(User, live, AgentKey.user_id, UserPassword.user_id, Authenticator.user_id)
            .outerjoin(Authenticator, Authenticator.user_id == User.id)
            .outerjoin(AgentKey, AgentKey.user_id == User.id)
            .outerjoin(UserPassword, UserPassword.user_id == User.id)
            .order_by(User.id)
        ).all()
    return [
        f"{user.name}: {user.email or 'not invited'}"
        + (", never signed in" if user.email and not (user.google_sub or password) else "")
        + (", has a password" if password else "")
        + (", has an authenticator" if app else "")
        + f", signed in on {sessions} browser(s)"
        + (", has an agent key" if key else "")
        for user, sessions, key, password, app in rows
    ]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m jobops.accounts")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    for command in ("invite", "sign-out", "uninvite", "new-key", "cancel-key", "new-phone"):
        commands.add_parser(command).add_argument("name")
    commands.choices["invite"].add_argument("email")
    args = parser.parse_args(argv)
    engine = make_engine()
    try:
        match args.command:
            case "invite":
                new = invite(engine, args.name, args.email)
                print(f"{args.name} can sign up or sign in now" + (" (a new user)" if new else ""))
            case "sign-out":
                print(f"{args.name} is signed out of {sign_out(engine, args.name)} browser(s)")
            case "new-phone":
                had = reset_authenticator(engine, args.name)
                print(
                    f"{args.name} connects a new authenticator app at the next sign-in"
                    if had
                    else f"{args.name} has no authenticator app connected"
                )
            case "uninvite":
                uninvite(engine, args.name)
                print(f"{args.name} cannot sign in any more, and their agent key is cancelled")
            case "new-key":
                key = new_key(engine, args.name)
                print(f"The key of {args.name}'s agent, shown only now. An earlier one is off:")
                print(key)
            case "cancel-key":
                had = cancel_key(engine, args.name)
                print(f"{args.name}'s agent key is " + ("cancelled" if had else "already off"))
            case _:
                print("\n".join(overview(engine, datetime.now(UTC))))
    except AccountError as exc:
        sys.exit(str(exc))
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
