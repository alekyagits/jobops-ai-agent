"""Each user's own mailbox, connected on the Job mailbox page (JOB-147, ADR 0022).

``connect`` tries the sign-in first and saves nothing when it is refused. The app password is
encrypted with ``JOBOPS_SECRET_KEY`` and is never shown again. Only Gmail can be connected: the
server is fixed, so that nobody can make JobOps talk to a server of their choice.

``check_all`` is the worker's hourly check. It reads every connected mailbox as its user, with
the rules of ``jobops.mailbox``, and then the one in ``.env`` unless ``JOBOPS_USER`` connected
their own. A mailbox that fails does not stop the others: what went wrong is kept as a short word
for the page, without anything the mail server said.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import Engine, delete, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.credentials import count_try
from jobops.db.models import ConnectedMailbox, Profile, User
from jobops.mailbox import Account, MailboxError, MailReport, SignInRefused, check, read, try_out
from jobops.secret_box import Unreadable, seal, unseal
from jobops.settings import get_settings
from jobops.users import UnknownUser, engine_for, person_of

log = logging.getLogger(__name__)

#: Google's, also for the addresses of companies that use Google for their email
HOST = "imap.gmail.com"
#: Sign-ins one user can try in 15 minutes
TRIES = 5
#: Strict, because the address is sent to the mail server as it is
_ADDRESS = re.compile(r"[a-z0-9._%+-]{1,64}@[a-z0-9-]+(\.[a-z0-9-]+)+", re.ASCII)
#: What Google shows in four groups. The account's own password hardly ever looks like it, so
#: it is refused here and never sent.
_APP_PASSWORD = re.compile(r"[a-z]{16}", re.ASCII)


class NotConnected(Exception):
    """Why the mailbox was not connected, in words for the page. Never holds the password."""


@dataclass(frozen=True)
class Connected:
    """What the page shows."""

    address: str
    connected_at: datetime
    checked_at: datetime | None  # the last check that worked
    problem: str | None  # of the latest check: refused, unreachable or unreadable


def connected(engine: Engine, user_id: int) -> Connected | None:
    with Session(engine) as s:
        row = s.get(ConnectedMailbox, user_id)
        if row is None:
            return None
        return Connected(row.address, row.connected_at, row.checked_at, row.problem)


def resume_address(engine: Engine, user_id: int) -> str:
    """The address on this user's resume, or empty. Companies write to that one, which can be
    another than they sign in to JobOps with."""
    with Session(engine_for(engine, user_id)) as s:
        details = s.scalars(
            select(Profile.resume).where(Profile.user_id == user_id).order_by(Profile.id)
        )
        return next((str(d["email"]) for d in details if d.get("email")), "")


def connect(engine: Engine, user_id: int, address: str, password: str, now: datetime) -> None:
    """Try the sign-in, then save it in place of an earlier one. Raises ``NotConnected``, or
    ``TooManyTries``: this must not become a way to guess the password of a mailbox."""
    address = address.strip().lower()
    password = re.sub(r"\s", "", password).lower()
    if len(address) > 254 or not _ADDRESS.fullmatch(address):
        raise NotConnected("Enter the whole address, such as name@gmail.com.")
    if not _APP_PASSWORD.fullmatch(password):
        raise NotConnected(
            "This is not an app password. Google shows one as 16 letters. Do not use the "
            "password of your Google account here."
        )
    count_try(engine, f"mailbox {user_id}", now, TRIES)
    try:
        try_out(_account(address, password))
    except SignInRefused as exc:
        raise NotConnected(
            "Google refused the sign-in. Check the address, and make a new app password."
        ) from exc
    except MailboxError as exc:
        log.warning("a mailbox could not be tried: %s", exc)
        raise NotConnected("Gmail could not be reached. Try again in a few minutes.") from exc
    values = {
        "address": address,
        "password": seal(password),
        "connected_at": now,
        "checked_at": None,
        "problem": None,
    }
    with engine.begin() as conn:
        conn.execute(
            insert(ConnectedMailbox)
            .values(user_id=user_id, **values)
            .on_conflict_do_update(index_elements=[ConnectedMailbox.user_id], set_=values)
        )


def disconnect(engine: Engine, user_id: int) -> bool:
    """Delete the address and the password. What was found in the emails stays."""
    with engine.begin() as conn:
        gone = delete(ConnectedMailbox).where(ConnectedMailbox.user_id == user_id)
        return conn.execute(gone).rowcount > 0


def check_one(engine: Engine, user_id: int) -> MailReport | None:
    """Read this user's connected mailbox now. None when there is none, or it failed."""
    with Session(engine) as s:
        row = s.get(ConnectedMailbox, user_id)
        if row is None:
            return None
        address, sealed = row.address, row.password
    report, problem = None, None
    try:
        report = read(person_of(engine, user_id), _account(address, unseal(sealed)))
    except UnknownUser:  # closed a moment ago
        return None
    except Unreadable:
        problem = "unreadable"
    except SignInRefused:
        problem = "refused"
    except MailboxError as exc:
        problem = "unreachable"
        log.info("why a mailbox was not read: %s", exc, extra={"user_id": user_id})
    if problem:
        log.warning("a connected mailbox was not read: %s", problem, extra={"user_id": user_id})
    values = {"problem": problem} | ({} if problem else {"checked_at": datetime.now(UTC)})
    with engine.begin() as conn:
        conn.execute(
            update(ConnectedMailbox)
            # Not when it was replaced meanwhile: this says nothing about the new one
            .where(ConnectedMailbox.user_id == user_id, ConnectedMailbox.password == sealed)
            .values(**values)
        )
    return report


def check_all(engine: Engine) -> int:
    """Read every connected mailbox and the one in ``.env``. Returns how many emails were new."""
    with Session(engine) as s:
        users = s.execute(
            select(User.id, User.name)
            .join(ConnectedMailbox, ConnectedMailbox.user_id == User.id)
            .where(User.closed_at.is_(None))
            .order_by(User.id)
        ).all()
    new = 0
    for user_id, _ in users:
        try:
            report = check_one(engine, user_id)
        except Exception:  # whatever it is, the others still get their emails
            log.exception("a connected mailbox was not read", extra={"user_id": user_id})
            continue
        new += report.new if report else 0
    settings = get_settings()
    if settings.jobops_mail_enabled and settings.jobops_user not in {name for _, name in users}:
        try:
            new += check(engine).new
        except MailboxError as exc:
            log.warning("the job mailbox was not read, trying again within the hour: %s", exc)
    return new


def _account(address: str, password: str) -> Account:
    return Account(host=HOST, port=993, user=address, password=password, folder="INBOX")
