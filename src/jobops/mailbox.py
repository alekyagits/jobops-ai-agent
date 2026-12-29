"""Read job emails from a mailbox, read-only (JOB-117).

The mailbox can be the person's own or one kept for job emails; JobOps reads it over IMAP.
Nothing in it is ever changed: the folder is opened with ``EXAMINE``, which makes the server
refuse changes, and headers are read with ``BODY.PEEK``, which leaves messages unread.

Each check looks at the sender and subject of the messages of the last ``LOOK_BACK`` that are
not stored yet. Only one that can be a job email is stored: it names a company the person
applied to where ``jobops.mail_matching`` looks for it, comes from a job system, or has a subject
about an application, and is no newsletter or notice (``jobops.mail_filter``). Of any other
message nothing is kept or logged, and its text is not read, except to find the first sender of
one forwarded by hand. When the text of a stored one shows that it is not about an application
(JOB-149), its sender and subject are removed again.

Four things are stored in ``job_email``: the sender, the subject, when the message arrived and
its message id, which keeps it from being stored twice. All of it was written by a stranger, so
it is data: it is cleaned and cut to a fixed length, and nothing in it is followed.

Then each message is matched to the applications it can be about (JOB-118) and sorted by what
it means (``jobops.mail_meaning``, JOB-119). That needs its text, which is read for this alone
and never stored or logged. An unmatched message is tried again after an application was added
or changed: the company's email often comes before the person marks the job as applied.

The worker checks when it starts and every hour: the mailbox in ``.env`` once
``JOBOPS_MAIL_ENABLED=true``, and those that users connected themselves
(``jobops.own_mailbox``, JOB-147).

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
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.errors import HeaderParseError
from email.header import decode_header, make_header
from email.message import Message
from email.parser import BytesHeaderParser, BytesParser
from typing import Any, Literal, cast

from opentelemetry import trace
from sqlalchemy import (
    Boolean,
    Engine,
    and_,
    delete,
    exists,
    func,
    literal,
    literal_column,
    or_,
    select,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import (
    Application,
    ApplicationEvent,
    JobEmail,
    JobEmailCandidate,
    Posting,
    Profile,
)
from jobops.mail_filter import about_application, worth_reading
from jobops.mail_matching import (
    FORWARDED_SUBJECT,
    Applied,
    Email,
    acknowledged,
    match,
    original,
)
from jobops.mail_meaning import Kind, classify
from jobops.postings.schema import html_to_text
from jobops.settings import Settings, get_settings
from jobops.users import Person, UnknownUser, current_person

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

#: How far back a check looks.
LOOK_BACK = timedelta(days=30)
#: Most messages one check looks at, the newest first, and how many the server is asked for at
#: once.
MAX_MESSAGES = 2000
BATCH = 100
TIMEOUT_S = 30.0
#: Longest sender or subject stored, and message id stored as it is.
MAX_TEXT = 500
MAX_ID = 200
#: Most of one message read for matching; attachments after it are not downloaded.
MAX_BODY_BYTES = 200_000

_NUMBER = re.compile(rb"\bUID (\d+)")
_BODY = f"(BODY.PEEK[]<0.{MAX_BODY_BYTES}>)"
_HEADERS = "(INTERNALDATE BODY.PEEK[HEADER.FIELDS (FROM SUBJECT MESSAGE-ID)])"
_ARRIVED = re.compile(rb'INTERNALDATE "\s*([^"]+)"')
_UNPRINTABLE = re.compile(r"[\x00-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069]+")


class MailboxError(Exception):
    """The mailbox could not be read. The message says why and never holds the password."""


class SignInRefused(MailboxError):
    """The mail server did not accept the address and the password."""


@dataclass(frozen=True)
class Account:
    """Where a mailbox is, and how to open it."""

    host: str
    port: int
    user: str
    password: str = field(repr=False)
    folder: str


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
    matched: int = 0  # about one application
    to_choose: int = 0  # about one of several
    unmatched: int = 0
    other: int = 0  # not about an application after all


def check(engine: Engine, settings: Settings | None = None) -> MailReport:
    """``read`` the mailbox in ``.env``, for ``JOBOPS_USER``. Raises ``MailboxError``."""
    settings = settings or get_settings()
    missing = missing_settings(settings)
    if missing:
        raise MailboxError(f"set {', '.join(missing)} in .env")
    try:
        person = current_person(engine)
    except UnknownUser as exc:
        raise MailboxError(str(exc)) from exc
    account = Account(
        host=settings.jobops_mail_host,
        port=settings.jobops_mail_port,
        user=settings.jobops_mail_user,
        password=settings.jobops_mail_password.get_secret_value(),
        folder=settings.jobops_mail_folder,
    )
    try:
        return read(person, account)
    except SignInRefused as exc:
        raise SignInRefused(
            f"{exc}: check JOBOPS_MAIL_USER and JOBOPS_MAIL_PASSWORD (Gmail needs an app password)"
        ) from None


def try_out(account: Account) -> None:
    """Sign in and open the folder, and read nothing. Raises ``MailboxError``."""
    with _open(account):
        pass


def read(person: Person, account: Account) -> MailReport:
    """Store the job emails that are not stored yet, and match them. Raises ``MailboxError``."""
    engine = person.engine  # only this person's emails and applications
    folder = f"{account.user.lower()}/{account.folder}"
    with tracer.start_as_current_span("mailbox check") as span, _open(account) as box:
        validity = _uid_validity(box)
        applied = _applied(engine, person.id)
        new = known = 0
        uids = _recent_uids(box) - _stored_uids(engine, folder, validity)
        for envelope in _read(box, sorted(uids)[-MAX_MESSAGES:]):
            if not _is_job_email(box, envelope, applied):
                continue
            if _store(engine, person.id, folder, validity, envelope):
                new += 1
            else:
                known += 1
        matched, to_choose, unmatched, other = _match_pending(box, person, folder, validity)
        span.set_attribute("jobops.mail.new", new)
        span.set_attribute("jobops.mail.known", known)
        span.set_attribute("jobops.mail.matched", matched)
        span.set_attribute("jobops.mail.to_choose", to_choose)
        span.set_attribute("jobops.mail.unmatched", unmatched)
        span.set_attribute("jobops.mail.other", other)
    report = MailReport(new, known, matched, to_choose, unmatched, other)
    # Counts only: senders and subjects are personal and stay out of the logs.
    log.info("mailbox checked: %d new, %d already known", new, known)
    if matched or to_choose or unmatched or other:
        log.info(
            "job emails: %d matched, %d to choose, %d unmatched, %d not about an application",
            matched,
            to_choose,
            unmatched,
            other,
        )
    return report


def missing_settings(settings: Settings) -> list[str]:
    values = {
        "JOBOPS_MAIL_HOST": settings.jobops_mail_host,
        "JOBOPS_MAIL_USER": settings.jobops_mail_user,
        "JOBOPS_MAIL_PASSWORD": settings.jobops_mail_password.get_secret_value(),
    }
    return [name for name, value in values.items() if not value]


@contextmanager
def _open(account: Account) -> Generator[imaplib.IMAP4]:
    """Signed in, with the folder open read-only. Every failure becomes a ``MailboxError``."""
    host = account.host
    try:
        box = imaplib.IMAP4_SSL(
            host,
            account.port,
            # Without a context, imaplib does not check the server's certificate.
            ssl_context=ssl.create_default_context(),
            timeout=TIMEOUT_S,
        )
    except (OSError, imaplib.IMAP4.error) as exc:
        raise MailboxError(f"could not reach {host}: {exc}") from exc
    try:
        _sign_in(box, account)
        status, _ = box.select(f'"{account.folder}"', readonly=True)
        if status != "OK":
            raise MailboxError(f"the mailbox has no folder {account.folder!r}")
        yield box
    except (OSError, imaplib.IMAP4.error) as exc:
        raise MailboxError(f"{host} stopped answering properly: {exc}") from exc
    finally:
        try:
            box.logout()
        except (OSError, imaplib.IMAP4.error):
            log.debug("the mailbox connection was already closed")


def _sign_in(box: imaplib.IMAP4, account: Account) -> None:
    try:
        box.login(account.user, account.password)
    except imaplib.IMAP4.abort:
        raise
    except (imaplib.IMAP4.error, UnicodeError):
        # Without the cause: what a server or codec says here can repeat what was sent.
        raise SignInRefused(f"{account.host} refused the sign-in") from None


def _uid_validity(box: imaplib.IMAP4) -> int:
    """UIDs only mean something together with this number; a new one starts them over."""
    _, data = box.response("UIDVALIDITY")
    value: Any = data[0] if data else None
    if not value:
        raise MailboxError("the mailbox does not number its messages (no UIDVALIDITY)")
    return int(value)


def _stored_uids(engine: Engine, folder: str, validity: int) -> set[int]:
    with Session(engine) as s:
        return set(
            s.scalars(
                select(JobEmail.uid).where(
                    JobEmail.mailbox == folder, JobEmail.uid_validity == validity
                )
            )
        )


def _recent_uids(box: imaplib.IMAP4) -> set[int]:
    since = (datetime.now(UTC) - LOOK_BACK).strftime("%d-%b-%Y")
    found = _uid(box, "SEARCH", "SINCE", since)
    return {int(n) for part in found if isinstance(part, bytes) for n in part.split()}


def _applied(engine: Engine, user_id: int) -> list[Applied]:
    applied_at = (
        select(func.min(ApplicationEvent.at))
        .where(
            ApplicationEvent.application_id == Application.id,
            ApplicationEvent.to_state == "applied",
        )
        .scalar_subquery()
    )
    with Session(engine) as s:
        rows = s.execute(
            select(Application.id, Posting.company_name, Posting.title, applied_at)
            .join(Posting, Posting.id == Application.posting_id)
            .join(Profile, Profile.id == Application.profile_id)
            .where(Application.state != "saved", Profile.user_id == user_id)
            .order_by(Application.id)
        )
        return [Applied(id_, company, title, at) for id_, company, title, at in rows]


def _is_job_email(box: imaplib.IMAP4, envelope: Envelope, applied: Sequence[Applied]) -> bool:
    email = Email(envelope.sender, envelope.subject)
    if FORWARDED_SUBJECT.match(email.subject):
        email = original(Email(email.sender, email.subject, _read_text(box, envelope.uid)))
    return worth_reading(email, match(email, applied))


def _uid(box: imaplib.IMAP4, command: str, *args: str) -> list[Any]:
    status, data = box.uid(command, *args)
    if status != "OK":
        raise MailboxError(f"the mailbox refused {command}")
    return data


def _read(box: imaplib.IMAP4, uids: Sequence[int]) -> Generator[Envelope]:
    """The headers of these messages. One deleted since the search is left out."""
    for start in range(0, len(uids), BATCH):
        numbers = ",".join(map(str, uids[start : start + BATCH]))
        parts: list[Any] = _uid(box, "FETCH", numbers, _HEADERS)
        messages: list[tuple[list[bytes], bytes]] = []
        for part in parts:
            if isinstance(part, tuple):  # what follows, then the headers themselves
                about, headers = cast("tuple[bytes, bytes]", part)
                messages.append(([about], headers))
            elif part and messages:  # the rest of the same message
                messages[-1][0].append(part)
        for about_parts, headers in messages:
            about = b" ".join(about_parts)
            uid, arrived = _NUMBER.search(about), _ARRIVED.search(about)
            if uid and arrived:
                yield parse_headers(int(uid[1]), headers, _parse_arrived(arrived[1]))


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
    return _plain(raw)


def _plain(text: str) -> str:
    clean = text.encode("utf-8", "replace").decode("utf-8")  # lone surrogates
    return " ".join(_UNPRINTABLE.sub(" ", clean).split())


def _store(engine: Engine, user_id: int, folder: str, validity: int, envelope: Envelope) -> bool:
    """True when the message is new. A known one only gets its new place in the mailbox,
    so that the next check starts after it."""
    place = {"mailbox": folder, "uid_validity": validity, "uid": envelope.uid}
    statement = (
        insert(JobEmail)
        .values(
            **place,
            user_id=user_id,
            message_id=envelope.message_id,
            sender=envelope.sender,
            subject=envelope.subject,
            received_at=envelope.received_at,
        )
        .on_conflict_do_update(index_elements=[JobEmail.user_id, JobEmail.message_id], set_=place)
        .returning(literal_column("xmax = 0", Boolean))
    )
    with engine.begin() as conn:
        return bool(conn.scalar(statement))


def _match_pending(
    box: imaplib.IMAP4, person: Person, folder: str, validity: int
) -> tuple[int, int, int, int]:
    """Match what is waiting for it. Returns how many matched, are a choice, did not match, and
    are not about an application."""
    engine, now = person.engine, datetime.now(UTC)
    applied = _applied(engine, person.id)
    with Session(engine) as s:
        unmatched_before_a_change = and_(
            JobEmail.kind != "other",
            ~exists().where(JobEmailCandidate.job_email_id == JobEmail.id),
            exists().where(Application.changed_at > JobEmail.matched_at),
        )
        waiting = s.execute(
            select(
                JobEmail.id,
                JobEmail.uid,
                JobEmail.sender,
                JobEmail.subject,
                JobEmail.received_at,
            )
            .where(
                JobEmail.user_id == person.id,
                JobEmail.mailbox == folder,
                JobEmail.uid_validity == validity,
                JobEmail.received_at > datetime.now(UTC) - LOOK_BACK,
                or_(JobEmail.kind.is_(None), unmatched_before_a_change),
            )
            .order_by(JobEmail.uid)
            .limit(MAX_MESSAGES)
        ).all()
    results = [0, 0, 0, 0]
    for id_, uid, sender, subject, received_at in waiting:
        email = original(Email(sender, subject, _read_text(box, uid)))
        found = match(email, applied)
        if not about_application(email, found):
            _store_match(engine, id_, Email("", ""), [], "other", now)
            results[3] += 1
            continue
        kind = classify(email.subject, email.text)
        if kind == "received":
            found = acknowledged(received_at, found)
        _store_match(engine, id_, email, found, kind, now)
        results[0 if len(found) == 1 else 1 if found else 2] += 1
    return results[0], results[1], results[2], results[3]


def _read_text(box: imaplib.IMAP4, uid: int) -> str:
    """The message's text, in memory only. Empty when it was deleted since."""
    parts: list[Any] = _uid(box, "FETCH", str(uid), _BODY)
    raw: list[bytes] = []
    for part in parts:
        if part and not isinstance(part, bytes):
            raw.append(part[1])
    return message_text(b"".join(raw))


def message_text(raw: bytes) -> str:
    """The plain text of a message, else its HTML as text. Never fails."""
    plain: list[str] = []
    html: list[str] = []
    for part in BytesParser().parsebytes(raw).walk():
        if part.get_content_disposition() == "attachment":
            continue
        kind = part.get_content_type()
        if kind == "text/plain":
            plain.append(_decoded(part))
        elif kind == "text/html":
            html.append(html_to_text(_decoded(part)) or "")
    text = "\n".join(plain)
    return text if text.strip() else "\n".join(html)


def _decoded(part: Message) -> str:
    data: Any = part.get_payload(decode=True)
    raw = data if isinstance(data, bytes) else b""
    try:
        return raw.decode(part.get_content_charset() or "utf-8", "replace")
    except LookupError:  # a charset that does not exist
        return raw.decode("utf-8", "replace")


def _store_match(
    engine: Engine,
    id_: int,
    email: Email,
    found: Sequence[Applied],
    kind: Kind | Literal["other"],
    now: datetime,
) -> None:
    """``now`` is from before the applications were compared, so a later change counts."""
    with engine.begin() as conn:
        conn.execute(
            update(JobEmail)
            .where(JobEmail.id == id_)
            .values(
                # For a message forwarded by hand: the company's, not the person's.
                sender=_plain(email.sender)[:MAX_TEXT],
                subject=_plain(email.subject)[:MAX_TEXT],
                matched_at=now,
                kind=kind,
            )
        )
        conn.execute(delete(JobEmailCandidate).where(JobEmailCandidate.job_email_id == id_))
        # An application removed from the tracker meanwhile is left out.
        still_there = select(literal(id_), Application.id).where(
            Application.id.in_([a.id for a in found])
        )
        conn.execute(
            insert(JobEmailCandidate).from_select(["job_email_id", "application_id"], still_there)
        )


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
    print(f"job emails: {report.new} new, {report.known} already known")
    print(
        f"matched: {report.matched}, to choose: {report.to_choose}, "
        f"unmatched: {report.unmatched}, not about an application: {report.other}"
    )
    if not settings.jobops_mail_enabled:
        print("The worker does not check it yet: set JOBOPS_MAIL_ENABLED=true and run make up.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
