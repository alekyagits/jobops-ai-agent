"""Read new messages from a separate job mailbox, read-only (JOB-117).

The person forwards job emails to a mailbox used for nothing else, and JobOps reads that one
over IMAP. Nothing in it is ever changed: the folder is opened with ``EXAMINE``, which makes
the server refuse changes, and headers are read with ``BODY.PEEK``, which leaves messages
unread.

Only four things are asked for and stored in ``job_email``: the sender, the subject, when the
message arrived and its message id. All of it was written by a stranger, so it is data: it is
cleaned and cut to a fixed length, and nothing in it is followed.

Each message is stored once, by its message id. The highest IMAP number (UID) stored for the
folder says where the next check goes on, so a check after days off picks up all that arrived
since. The first check goes back ``FIRST_LOOK``. One check takes at most ``MAX_MESSAGES``, the
oldest first, and the next one goes on from there.

Off until ``JOBOPS_MAIL_ENABLED=true``. Then the worker checks when it starts and every hour.

    python -m jobops.mailbox check    # one check now: tries the settings in .env
"""

from __future__ import annotations

import argparse
import hashlib
import imaplib
import logging
import re
import ssl
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.parser import BytesHeaderParser
from typing import Any

from opentelemetry import trace
from sqlalchemy import Boolean, Engine, func, literal_column, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import JobEmail
from jobops.settings import Settings, get_settings

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

#: How far back the first check of a mailbox goes.
FIRST_LOOK = timedelta(days=30)
MAX_MESSAGES = 200
TIMEOUT_S = 30.0
#: Longest sender or subject stored, and message id stored as it is.
MAX_TEXT = 500
MAX_ID = 200

_HEADERS = "(INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT MESSAGE-ID)])"
_ARRIVED = re.compile(rb'INTERNALDATE "\s*([^"]+)"')
_UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]+")


class MailboxError(Exception):
    """The mailbox could not be read. The message says why and never holds the password."""


@dataclass(frozen=True)
class Envelope:
    """What is kept of one message."""

    uid: int
    message_id: str
    sender: str
    subject: str
    received_at: datetime


@dataclass(frozen=True)
class MailReport:
    new: int
    known: int  # seen before, for example moved back into the folder
    more: bool  # MAX_MESSAGES was reached: the next check goes on


def check(engine: Engine, settings: Settings | None = None) -> MailReport:
    """Store the messages that arrived since the last check. Raises ``MailboxError``."""
    settings = settings or get_settings()
    missing = missing_settings(settings)
    if missing:
        raise MailboxError(f"set {', '.join(missing)} in .env")
    folder = f"{settings.jobops_mail_user.lower()}/{settings.jobops_mail_folder}"
    with tracer.start_as_current_span("mailbox check") as span, _open(settings) as box:
        validity = _uid_validity(box)
        last = _last_uid(engine, folder, validity)
        uids = _new_uids(box, last)
        new = known = 0
        for uid in uids[:MAX_MESSAGES]:
            envelope = _read(box, uid)
            if envelope is None:  # deleted since the search
                continue
            if _store(engine, folder, validity, envelope):
                new += 1
            else:
                known += 1
        span.set_attribute("jobops.mail.new", new)
        span.set_attribute("jobops.mail.known", known)
    report = MailReport(new, known, more=len(uids) > MAX_MESSAGES)
    # Counts only: senders and subjects are personal and stay out of the logs.
    log.info("mailbox checked: %d new, %d already known", new, known)
    return report


def missing_settings(settings: Settings) -> list[str]:
    values = {
        "JOBOPS_MAIL_HOST": settings.jobops_mail_host,
        "JOBOPS_MAIL_USER": settings.jobops_mail_user,
        "JOBOPS_MAIL_PASSWORD": settings.jobops_mail_password.get_secret_value(),
    }
    return [name for name, value in values.items() if not value]


@contextmanager
def _open(settings: Settings) -> Generator[imaplib.IMAP4]:
    """Signed in, with the folder open read-only. Every failure becomes a ``MailboxError``."""
    host = settings.jobops_mail_host
    try:
        box = imaplib.IMAP4_SSL(
            host,
            settings.jobops_mail_port,
            # Without a context, imaplib does not check the server's certificate.
            ssl_context=ssl.create_default_context(),
            timeout=TIMEOUT_S,
        )
    except (OSError, imaplib.IMAP4.error) as exc:
        raise MailboxError(f"could not reach {host}: {exc}") from exc
    try:
        _sign_in(box, settings)
        status, _ = box.select(f'"{settings.jobops_mail_folder}"', readonly=True)
        if status != "OK":
            raise MailboxError(f"the mailbox has no folder {settings.jobops_mail_folder!r}")
        yield box
    except (OSError, imaplib.IMAP4.error) as exc:
        raise MailboxError(f"{host} stopped answering properly: {exc}") from exc
    finally:
        try:
            box.logout()
        except (OSError, imaplib.IMAP4.error):
            log.debug("the mailbox connection was already closed")


def _sign_in(box: imaplib.IMAP4, settings: Settings) -> None:
    try:
        box.login(settings.jobops_mail_user, settings.jobops_mail_password.get_secret_value())
    except imaplib.IMAP4.abort:
        raise
    except (imaplib.IMAP4.error, UnicodeError):
        # Without the cause: what a server or codec says here can repeat what was sent.
        raise MailboxError(
            f"{settings.jobops_mail_host} refused the sign-in: check JOBOPS_MAIL_USER and "
            "JOBOPS_MAIL_PASSWORD (Gmail needs an app password)"
        ) from None


def _uid_validity(box: imaplib.IMAP4) -> int:
    """UIDs only mean something together with this number; a new one starts them over."""
    _, data = box.response("UIDVALIDITY")
    value: Any = data[0] if data else None
    if not value:
        raise MailboxError("the mailbox does not number its messages (no UIDVALIDITY)")
    return int(value)


def _last_uid(engine: Engine, folder: str, validity: int) -> int | None:
    with Session(engine) as s:
        return s.scalar(
            select(func.max(JobEmail.uid)).where(
                JobEmail.mailbox == folder, JobEmail.uid_validity == validity
            )
        )


def _new_uids(box: imaplib.IMAP4, last: int | None) -> list[int]:
    if last is None:
        since = (datetime.now(UTC) - FIRST_LOOK).strftime("%d-%b-%Y")
        found = _uid(box, "SEARCH", "SINCE", since)
    else:
        found = _uid(box, "SEARCH", "UID", f"{last + 1}:*")
    uids = sorted({int(n) for part in found if isinstance(part, bytes) for n in part.split()})
    # "7:*" also returns the newest message when its number is below 7.
    return [uid for uid in uids if last is None or uid > last]


def _uid(box: imaplib.IMAP4, command: str, *args: str) -> list[Any]:
    status, data = box.uid(command, *args)
    if status != "OK":
        raise MailboxError(f"the mailbox refused {command}")
    return data


def _read(box: imaplib.IMAP4, uid: int) -> Envelope | None:
    raw: list[bytes] = []
    about: list[bytes] = []
    parts: list[Any] = _uid(box, "FETCH", str(uid), _HEADERS)
    for part in parts:
        if isinstance(part, bytes):
            about.append(part)
        elif part:  # a pair: what follows, then the headers themselves
            about.append(part[0])
            raw.append(part[1])
    arrived = _ARRIVED.search(b" ".join(about))
    if arrived is None:
        return None
    return parse_headers(uid, b"".join(raw), _parse_arrived(arrived[1]))


def _parse_arrived(value: bytes) -> datetime:
    try:
        return datetime.strptime(value.decode("ascii"), "%d-%b-%Y %H:%M:%S %z").astimezone(UTC)
    except ValueError as exc:
        raise MailboxError("the mailbox sent a date that cannot be read") from exc


def parse_headers(uid: int, raw: bytes, received_at: datetime) -> Envelope:
    """Never fails: a header that cannot be decoded is kept as it was sent."""
    headers = BytesHeaderParser().parsebytes(raw)
    sender = _text(headers.get("From"))
    subject = _text(headers.get("Subject"))
    message_id = _text(headers.get("Message-ID"))
    if not message_id or len(message_id) > MAX_ID:
        same = "\n".join((message_id, sender, subject, "" if message_id else str(received_at)))
        message_id = f"sha256:{hashlib.sha256(same.encode()).hexdigest()}"
    return Envelope(uid, message_id, sender[:MAX_TEXT], subject[:MAX_TEXT], received_at)


def _text(value: Any) -> str:
    """A header as one line of plain text: decoded, without control or direction marks."""
    raw = "" if value is None else str(value)
    try:
        raw = str(make_header(decode_header(raw)))
    except (HeaderParseError, LookupError, ValueError):
        log.debug("a header could not be decoded and is kept as sent")
    clean = raw.encode("utf-8", "replace").decode("utf-8")  # lone surrogates
    return " ".join(_UNPRINTABLE.sub(" ", clean).split())


def _store(engine: Engine, folder: str, validity: int, envelope: Envelope) -> bool:
    """True when the message is new. A known one only gets its new place in the mailbox,
    so that the next check starts after it."""
    place = {"mailbox": folder, "uid_validity": validity, "uid": envelope.uid}
    statement = (
        insert(JobEmail)
        .values(
            **place,
            message_id=envelope.message_id,
            sender=envelope.sender,
            subject=envelope.subject,
            received_at=envelope.received_at,
        )
        .on_conflict_do_update(index_elements=[JobEmail.message_id], set_=place)
        .returning(literal_column("xmax = 0", Boolean))
    )
    with engine.begin() as conn:
        return bool(conn.scalar(statement))


def main(argv: list[str] | None = None) -> int:
    from jobops.db import make_engine
    from jobops.telemetry import configure_logging

    parser = argparse.ArgumentParser(prog="python -m jobops.mailbox")
    parser.add_subparsers(dest="command", required=True).add_parser(
        "check", help="read new messages once, with the settings in .env"
    )
    parser.parse_args(argv)
    configure_logging()
    settings = get_settings()
    try:
        report = check(make_engine(), settings)
    except MailboxError as exc:
        print(f"mailbox: {exc}", file=sys.stderr)
        return 1
    print(f"mailbox: {report.new} new, {report.known} already known")
    if report.more:
        print("There are more messages: run it again, or let the worker go on.")
    if not settings.jobops_mail_enabled:
        print("The worker does not check it yet: set JOBOPS_MAIL_ENABLED=true and run make up.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
