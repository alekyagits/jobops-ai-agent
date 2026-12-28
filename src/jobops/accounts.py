"""Who may sign in, who is signed in, and the key of each user's agent (JOB-101).

- An **invite** is a user with an email address. The first sign-in with a Google account of
  that address ties the user to the account's permanent id. From then on only the id counts,
  so an address that Google gives to someone else later opens nothing.
- **Removing access** closes the account: sign-in, sessions and the agent key end at once, and
  the data stays for ``KEPT_FOR``. Within that time, the same address can come back to it;
  after it, ``jobops.retention`` deletes everything (JOB-128).
- An **admin** may use the Users page. Only a command here makes or unmakes one, and there is
  always one left.
- A **session** is a random token in a cookie. It ends after ``IDLE`` without a visit, after
  ``LONGEST`` in any case, and at once when the person signs out.
- An **agent key** lets one agent work for one user. There is one per user; a new one
  replaces it.

The database keeps only a hash of tokens and keys, so nobody can sign in with a copy of it.
They are long and random, so a plain SHA-256 is enough: there is nothing to guess.

Command line (``make users``, ``make invite``, ``make sign-out``, ``make uninvite``,
``make new-phone``, ``make agent-key``, ``make admin``)::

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
    AccountEvent,
    AgentKey,
    Authenticator,
    BackupCode,
    ConnectedMailbox,
    EmailLink,
    Onboarding,
    PendingSignIn,
    Profile,
    User,
    UserPassword,
    UserSession,
)
from jobops.postings.area import own_regions
from jobops.regions import REGIONS
from jobops.retention import KEPT_FOR

IDLE = timedelta(days=7)
LONGEST = timedelta(days=30)
#: Who did it, in the record of changes, when it was one of the commands
COMMAND = "a command"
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
        user_id = s.scalar(
            select(User.id).where(User.google_sub == account.sub, User.closed_at.is_(None))
        )
        if user_id is None and account.by_google:
            user_id = s.scalar(
                update(User)
                .where(
                    User.email == account.email.lower(),
                    User.google_sub.is_(None),
                    User.closed_at.is_(None),
                )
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
                User.closed_at.is_(None),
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


def key_made_at(engine: Engine, user_id: int) -> datetime | None:
    """When this user's key was made, or None without one."""
    with Session(engine) as s:
        return s.scalar(select(AgentKey.created_at).where(AgentKey.user_id == user_id))


def new_key(engine: Engine, name: str, by: str = COMMAND) -> str:
    """A key for this user's agent. An earlier one stops working."""
    key = secrets.token_urlsafe(32)
    with Session(engine) as s:
        user = _user(s, name)
        if user.closed_at is not None:
            raise AccountError(f"{name} has no access; invite them first")
        values = {"token_hash": _hash(key), "created_at": func.now()}
        s.execute(
            insert(AgentKey)
            .values(user_id=user.id, **values)
            .on_conflict_do_update(index_elements=[AgentKey.user_id], set_=values)
        )
        note(s, by, "made an agent key", name)
        s.commit()
    return key


def cancel_key(engine: Engine, name: str, by: str = COMMAND) -> bool:
    """False when there was none."""
    with Session(engine) as s:
        user_id = _user(s, name).id
        gone = s.scalars(
            delete(AgentKey).where(AgentKey.user_id == user_id).returning(AgentKey.user_id)
        ).all()
        if gone:
            note(s, by, "cancelled the agent key", name)
        s.commit()
        return bool(gone)


# --- users ------------------------------------------------------------------------------


def _user(s: Session, name: str) -> User:
    user = s.scalars(select(User).where(User.name == name)).one_or_none()
    if user is None:
        known = ", ".join(s.scalars(select(User.name).order_by(User.id)))
        raise AccountError(f"no such user: {name!r}; there is {known}")
    return user


def note(s: Session, by: str, action: str, subject: str, now: datetime | None = None) -> None:
    """Add to the record of changes, together with the change itself."""
    now = now or datetime.now(UTC)
    s.execute(
        insert(AccountEvent).values(happened_at=now, actor=by, action=action, subject=subject)
    )


def _lock(s: Session, user_id: int) -> None:
    """End their sessions, password, links, authenticator and connected mailbox."""
    for table in (UserPassword, EmailLink, ConnectedMailbox):
        s.execute(delete(table).where(table.user_id == user_id))
    _forget_app(s, user_id)


def _forget_app(s: Session, user_id: int) -> None:
    for table in (UserSession, PendingSignIn, Authenticator, BackupCode):
        s.execute(delete(table).where(table.user_id == user_id))


def reset_authenticator(engine: Engine, name: str, by: str = COMMAND) -> bool:
    """For a user without phone and backup codes: the next sign-in connects a new app. They
    are signed out everywhere. False when no app was connected."""
    with Session(engine) as s:
        user_id = _user(s, name).id
        had = s.scalar(select(Authenticator.user_id).where(Authenticator.user_id == user_id))
        _forget_app(s, user_id)
        note(s, by, "reset the authenticator", name)
        s.commit()
    return had is not None


def invite(engine: Engine, name: str, email: str, by: str = COMMAND) -> bool:
    """Let this address sign up and sign in as ``name``. True when the user is new.

    Another address than before signs the user out, and forgets the Google account and the
    password. An address whose account was closed gets that account back, under its name; the
    data of a closed account never goes to another address."""
    email = email.strip().lower()
    if not NAME.fullmatch(name):
        raise AccountError("NAME must be lowercase letters, digits and dashes, such as bela")
    if not EMAIL.fullmatch(email):
        raise AccountError("EMAIL must be an email address")
    with Session(engine) as s:
        theirs = s.scalars(select(User).where(User.email == email)).one_or_none()
        if theirs is not None and theirs.closed_at is not None:
            if theirs.name != name:
                raise AccountError(f"this address had an account; use its name, {theirs.name!r}")
            theirs.closed_at = None
            note(s, by, "reopened the account", name)
            s.commit()
            return False
        if theirs is not None and theirs.name != name:
            raise AccountError(f"this address already signs in as {theirs.name!r}")
        user = s.scalars(select(User).where(User.name == name)).one_or_none()
        if user is not None and user.closed_at is not None:
            raise AccountError(f"{name!r} is the closed account of someone else; use another name")
        # The admin's page may not change an address: that would hand one person's data over
        if user is not None and by != COMMAND:
            raise AccountError(f"the name {name!r} is taken")
        new = user is None
        if user is None:
            s.execute(insert(User).values(name=name, email=email))
            note(s, by, "invited", name)
        elif user.email != email:
            user.email, user.google_sub = email, None
            _lock(s, user.id)
            note(s, by, "changed the address", name)
        s.commit()
    return new


def sign_out(engine: Engine, name: str, by: str = COMMAND) -> int:
    """End every session of this user, on all devices; how many there were."""
    with Session(engine) as s:
        user_id = _user(s, name).id
        s.execute(delete(PendingSignIn).where(PendingSignIn.user_id == user_id))
        ended = s.scalars(
            delete(UserSession).where(UserSession.user_id == user_id).returning(UserSession.user_id)
        ).all()
        note(s, by, "signed out everywhere", name)
        s.commit()
    return len(ended)


def uninvite(engine: Engine, name: str, by: str = COMMAND, now: datetime | None = None) -> None:
    """Close the account: no more sign-in and no agent key. The data stays for ``KEPT_FOR``."""
    now = now or datetime.now(UTC)
    with Session(engine) as s:
        user = _user(s, name)
        if user.is_admin:
            raise AccountError(f"{name} is an admin; take that away first: make not-admin")
        if user.closed_at is not None or user.email is None:
            raise AccountError(f"{name} has no access already")
        user.closed_at, user.google_sub = now, None
        _lock(s, user.id)
        s.execute(delete(AgentKey).where(AgentKey.user_id == user.id))
        note(s, by, "removed access", name, now)
        s.commit()


# --- admins -----------------------------------------------------------------------------


def is_admin(engine: Engine, user_id: int) -> bool:
    with Session(engine) as s:
        return bool(s.scalar(select(User.is_admin).where(User.id == user_id)))


def set_admin(engine: Engine, name: str, admin: bool) -> None:
    """Only the commands call this: the role of the Users page may not."""
    with Session(engine) as s:
        # Locked, so that two admins cannot take it from each other at once
        admins = s.scalars(select(User).where(User.is_admin).with_for_update()).all()
        user = _user(s, name)
        if admin and (user.closed_at is not None or user.email is None):
            raise AccountError(f"{name} has no access; invite them first")
        if not admin and [u.id for u in admins] == [user.id]:
            raise AccountError(f"{name} is the only admin; make another one first")
        if user.is_admin != admin:
            user.is_admin = admin
            note(s, COMMAND, "made an admin" if admin else "is no admin any more", name)
        s.commit()


# --- the list ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Account:
    """What the admin sees of a user: nothing they keep in JobOps."""

    name: str
    email: str | None
    admin: bool
    country: str  # empty until they chose one
    google: bool
    password: bool
    authenticator: bool
    sessions: int
    key: bool
    closed_at: datetime | None

    @property
    def signed_in_before(self) -> bool:
        return self.google or self.password

    @property
    def kept_until(self) -> datetime | None:
        return self.closed_at + KEPT_FOR if self.closed_at else None


def accounts(engine: Engine, now: datetime) -> list[Account]:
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
        regions: dict[int, set[str]] = {}
        for user_id, region in s.execute(select(Onboarding.user_id, Onboarding.region)):
            regions[user_id] = {region}
        for user_id, places in s.execute(select(Profile.user_id, Profile.locations)):
            regions.setdefault(user_id, set()).update(own_regions(places))
        return [
            Account(
                name=user.name,
                email=user.email,
                admin=user.is_admin,
                country=" and ".join(
                    r.country for r in REGIONS.values() if r.name in regions.get(user.id, ())
                ),
                google=user.google_sub is not None,
                password=bool(password),
                authenticator=bool(app),
                sessions=sessions,
                key=bool(key),
                closed_at=user.closed_at,
            )
            for user, sessions, key, password, app in rows
        ]


def events(engine: Engine, many: int = 20) -> list[AccountEvent]:
    """The newest changes to accounts."""
    with Session(engine) as s:
        return list(s.scalars(select(AccountEvent).order_by(AccountEvent.id.desc()).limit(many)))


def overview(engine: Engine, now: datetime) -> list[str]:
    return [
        f"{a.name}: closed, data kept until {a.kept_until:%Y-%m-%d}"
        if a.kept_until
        else f"{a.name}: {a.email or 'not invited'}"
        + (", admin" if a.admin else "")
        + (", never signed in" if a.email and not a.signed_in_before else "")
        + (", has a password" if a.password else "")
        + (", has an authenticator" if a.authenticator else "")
        + f", signed in on {a.sessions} browser(s)"
        + (", has an agent key" if a.key else "")
        for a in accounts(engine, now)
    ]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m jobops.accounts")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list")
    for command in (
        "invite",
        "sign-out",
        "uninvite",
        "new-key",
        "cancel-key",
        "new-phone",
        "admin",
        "not-admin",
    ):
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
                print(
                    f"{args.name} cannot sign in any more, and their agent key is cancelled. "
                    f"Their data is deleted in {KEPT_FOR.days} days"
                )
            case "admin" | "not-admin":
                set_admin(engine, args.name, args.command == "admin")
                print(f"{args.name} is {'an' if args.command == 'admin' else 'no'} admin now")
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
