"""The job mailbox (JOB-117), read by the real IMAP client from a small made-up server.

The server knows only the commands that read. Anything that could change a message is refused
and fails the test."""

from __future__ import annotations

import imaplib
import logging
import re
import socketserver
import ssl
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from procrastinate.testing import InMemoryConnector
from pydantic import ValidationError
from sqlalchemy import Engine, delete, select, text, update
from sqlalchemy.orm import Session

from jobops import mailbox, worker
from jobops.db.models import Application, JobEmail, JobEmailCandidate, Posting, Profile, User
from jobops.mailbox import MailboxError, check, parse_headers
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.settings import Settings, get_settings
from jobops.tracker import Stage, change_stage

SECRET = "made-up-password"  # noqa: S105
EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
ARRIVED = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
INDIA = timezone(timedelta(hours=5, minutes=30))
READS = {"CAPABILITY", "LOGIN", "EXAMINE", "UID SEARCH", "UID FETCH", "LOGOUT"}


@pytest.fixture(scope="module")
def anyio_backend() -> str:
    return "asyncio"


@dataclass
class FakeServer:
    """What the server holds, and what it was asked."""

    messages: dict[int, bytes] = field(default_factory=dict[int, bytes])
    validity: int = 1
    folder: str = "INBOX"
    host: str = "mail.example.com"
    secret: str = SECRET
    port: int = 0
    commands: list[str] = field(default_factory=list[str])
    texts: dict[int, bytes] = field(default_factory=dict[int, bytes])
    gone: set[int] = field(default_factory=set[int])  # deleted between search and fetch
    late_uid: bool = False  # some servers send the date after the headers
    drop_on: str = ""  # hang up at this command

    def add(self, uid: int, subject: str = "Thank you for applying", **headers: str) -> None:
        lines = {
            "From": "Example Corp <jobs@example.com>",
            "Subject": subject,
            "Message-ID": f"<{uid}@example.com>",
            **{name.replace("_", "-"): value for name, value in headers.items()},
        }
        raw = "".join(f"{name}: {value}\r\n" for name, value in lines.items() if value)
        self.messages[uid] = raw.encode() + b"\r\n"

    def answer(self, line: str) -> tuple[bytes, str]:
        """(untagged part, "OK ..." or "NO ...")"""
        words = line.split()
        name = " ".join(words[:2]).upper() if words[0].upper() == "UID" else words[0].upper()
        self.commands.append(line.replace(self.secret, "***"))
        if name not in READS:
            return b"", "BAD read-only server"
        if name == "CAPABILITY":
            return b"* CAPABILITY IMAP4REV1\r\n", "OK"
        if name == "LOGIN" and self.secret not in line:
            return b"", f"NO wrong password {words[-1]}"
        if name == "EXAMINE":
            if line.split(" ", 1)[1] != f'"{self.folder}"':
                return b"", "NO no such folder"
            about = f"* {len(self.messages)} EXISTS\r\n* OK [UIDVALIDITY {self.validity}] ok\r\n"
            return about.encode(), "OK [READ-ONLY] done"
        if name == "UID SEARCH":
            found = self.search(words[2:])
            return f"* SEARCH {' '.join(map(str, found))}\r\n".encode(), "OK"
        if name == "UID FETCH":
            return b"".join(self.fetch(int(n), line) for n in words[2].split(",")), "OK"
        return b"", "OK"

    def search(self, words: list[str]) -> list[int]:
        uids = sorted(self.messages, reverse=True)  # the order is up to the server
        assert words[0] == "SINCE"
        datetime.strptime(words[1], "%d-%b-%Y")
        return uids

    def fetch(self, uid: int, line: str) -> bytes:
        if uid in self.gone:
            return b""
        raw = self.messages[uid]
        if "BODY.PEEK[]<0.200000>" in line:
            raw = raw.removesuffix(b"\r\n") + self.texts.get(uid, b"\r\n")
            return b"* 1 FETCH (UID %d BODY[]<0> {%d}\r\n%s)\r\n" % (uid, len(raw), raw)
        assert "BODY.PEEK[HEADER.FIELDS (FROM SUBJECT MESSAGE-ID)]" in line
        local = ARRIVED.astimezone(INDIA).strftime("%d-%b-%Y %H:%M:%S %z")
        date = f'INTERNALDATE "{local}"'.encode()
        body = b"BODY[HEADER.FIELDS (FROM SUBJECT MESSAGE-ID)] {%d}\r\n%s" % (len(raw), raw)
        parts = (body, b" " + date) if self.late_uid else (date + b" ", body)
        return b"* 1 FETCH (UID %d %s%s)\r\n" % (uid, *parts)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeServer]:
    fake = FakeServer()

    class Handler(socketserver.StreamRequestHandler):
        def handle(self) -> None:
            self.wfile.write(b"* OK ready\r\n")
            for raw in self.rfile:
                tag, line = raw.decode().strip().split(" ", 1)
                if fake.drop_on and fake.drop_on in line:
                    return
                untagged, status = fake.answer(line)
                self.wfile.write(untagged + f"{tag} {status} done\r\n".encode())
                if line == "LOGOUT":
                    return

    def connect(host: str, port: int, *, ssl_context: Any, timeout: float) -> imaplib.IMAP4:
        assert (host, port) == (fake.host, 993)
        assert ssl_context.verify_mode == ssl.CERT_REQUIRED
        assert ssl_context.check_hostname
        return imaplib.IMAP4("127.0.0.1", fake.port, timeout=5)

    with socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler) as tcp:
        tcp.daemon_threads = True
        fake.port = tcp.server_address[1]
        threading.Thread(target=tcp.serve_forever, args=(0.05,), daemon=True).start()
        monkeypatch.setattr(imaplib, "IMAP4_SSL", connect)
        yield fake
        tcp.shutdown()


def settings(**changes: Any) -> Settings:
    values: dict[str, Any] = {
        "jobops_mail_enabled": True,
        "jobops_mail_host": "mail.example.com",
        "jobops_mail_user": "Jobs@example.com",
        "jobops_mail_password": SECRET,
    }
    return Settings(**(values | changes))


@pytest.fixture
def db(engine: Engine) -> Engine:
    with engine.begin() as conn:
        conn.execute(delete(JobEmail))
    return engine


def stored(engine: Engine) -> list[JobEmail]:
    with Session(engine) as s:
        return list(s.scalars(select(JobEmail).order_by(JobEmail.uid)))


def counts(engine: Engine, **changes: Any) -> tuple[int, int]:
    report = check(engine, settings(**changes))
    return report.new, report.known


def test_a_message_is_stored_once(db: Engine, server: FakeServer) -> None:
    server.add(5)
    server.add(6, "Interview")
    assert counts(db) == (2, 0)
    assert counts(db) == (0, 0)
    server.add(9, "Your application")
    assert counts(db) == (1, 0)

    rows = stored(db)
    assert [r.subject for r in rows] == ["Thank you for applying", "Interview", "Your application"]
    assert rows[0].sender == "Example Corp <jobs@example.com>"
    assert rows[0].message_id == "<5@example.com>"
    assert rows[0].received_at == ARRIVED
    searches = [c for c in server.commands if c.startswith("UID SEARCH")]
    since = (datetime.now(UTC) - timedelta(days=30)).strftime("%d-%b-%Y")
    assert searches == [f"UID SEARCH SINCE {since}"] * 3
    fetched = [c.split()[2] for c in server.commands if "HEADER.FIELDS" in c]
    assert fetched == ["5,6", "9"]  # a stored message is not read again


def test_only_commands_that_read_are_sent(db: Engine, server: FakeServer) -> None:
    server.add(1)
    check(db, settings())
    sent = {re.sub(r"^(UID \w+|\w+).*", r"\1", c) for c in server.commands}
    assert sent <= READS
    assert "EXAMINE" in sent


def test_a_renumbered_mailbox_stores_nothing_twice(db: Engine, server: FakeServer) -> None:
    server.add(5)
    server.add(6)
    check(db, settings())
    server.validity = 2
    server.messages = {1: server.messages[5], 2: server.messages[6]}
    server.add(3, Message_ID="<new@example.com>")
    assert counts(db) == (1, 2)
    assert counts(db) == (0, 0)  # known by their new numbers
    assert len(stored(db)) == 3


def test_another_mailbox_starts_from_its_own_beginning(db: Engine, server: FakeServer) -> None:
    server.add(50)
    check(db, settings())
    server.messages.clear()
    server.add(2)
    assert counts(db, jobops_mail_user="other@example.com") == (1, 0)


def test_many_messages_are_read_in_batches_and_the_newest_count(
    db: Engine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mailbox, "BATCH", 2)
    monkeypatch.setattr(mailbox, "MAX_MESSAGES", 3)
    for uid in (1, 2, 3, 4):
        server.add(uid)
    assert counts(db) == (3, 0)
    assert [r.uid for r in stored(db)] == [2, 3, 4]
    assert [r.message_id for r in stored(db)] == [f"<{n}@example.com>" for n in (2, 3, 4)]


def test_a_message_deleted_meanwhile_and_a_late_date_are_fine(
    db: Engine, server: FakeServer
) -> None:
    server.add(1)
    server.add(2)
    server.gone = {1}
    server.late_uid = True
    assert counts(db) == (1, 0)
    assert stored(db)[0].received_at == ARRIVED


def test_an_empty_mailbox_and_a_folder_with_a_space(db: Engine, server: FakeServer) -> None:
    server.folder = "Job mail"
    assert counts(db, jobops_mail_folder="Job mail") == (0, 0)


def test_a_wrong_password_is_explained_without_showing_it(db: Engine, server: FakeServer) -> None:
    for wrong in ("wrong-one", "wr\u00f6ng"):  # the server repeats the first; imaplib the second
        with pytest.raises(MailboxError, match="refused the sign-in") as caught:
            check(db, settings(jobops_mail_password=wrong))
        assert wrong not in str(caught.value)
        assert caught.value.__cause__ is None


def test_other_failures_are_explained(
    db: Engine, server: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(MailboxError, match="no folder 'Jobs'"):
        check(db, settings(jobops_mail_folder="Jobs"))
    with pytest.raises(MailboxError, match="JOBOPS_MAIL_USER, JOBOPS_MAIL_PASSWORD"):
        check(db, settings(jobops_mail_user="", jobops_mail_password=""))
    server.add(1)
    server.drop_on = "UID FETCH"
    with pytest.raises(MailboxError, match="stopped answering"):
        check(db, settings())

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise ssl.SSLCertVerificationError("certificate verify failed")

    monkeypatch.setattr(imaplib, "IMAP4_SSL", refuse)
    with pytest.raises(MailboxError, match=r"could not reach mail\.example\.com: .*certificate"):
        check(db, settings())


def test_nothing_personal_is_logged(
    db: Engine, server: FakeServer, caplog: pytest.LogCaptureFixture
) -> None:
    server.add(1, "Very private interview")
    with caplog.at_level(logging.DEBUG):
        check(db, settings())
    assert "1 new" in caplog.text
    for private in ("private interview", "example.com", SECRET):
        assert private not in caplog.text


def envelope(raw: str | bytes) -> mailbox.Envelope:
    return parse_headers(1, raw if isinstance(raw, bytes) else raw.encode(), ARRIVED)


def test_encoded_and_folded_headers_become_one_plain_line() -> None:
    found = envelope(
        "From: =?utf-8?q?Caf=C3=A9_Corp?= <jobs@example.com>\r\n"
        "Subject: =?utf-8?b?WW91ciBhcHBsaWNhdGlvbg==?=\r\n for Backend\r\n\tEngineer\r\n"
        "Message-ID:\r\n <a@example.com>\r\n\r\n"
    )
    assert found.sender == "Café Corp <jobs@example.com>"
    assert found.subject == "Your application for Backend Engineer"
    assert found.message_id == "<a@example.com>"


@pytest.mark.parametrize(
    "subject",
    [
        b"=?no-such-charset?q?hello?=",
        b"=?utf-8?b?not base64!?=",
        b"raw bytes \xff\xfe hello",
        b"=?utf-8?q?null=00_and_=E2=80=AEturned?= hello",
        b"hello " + b"x" * 5000,
    ],
)
def test_any_subject_can_be_stored(db: Engine, server: FakeServer, subject: bytes) -> None:
    server.messages[1] = (
        b"From: x@lever.co\r\nSubject: " + subject + b"\r\nMessage-ID: <1@example.com>\r\n\r\n"
    )
    assert counts(db) == (1, 0)
    kept = stored(db)[0].subject
    assert len(kept) <= mailbox.MAX_TEXT
    assert not re.search(r"[\x00-\x1f\u202e]", kept)


def test_a_missing_or_huge_message_id_still_tells_messages_apart() -> None:
    bare = envelope("From: a@example.com\r\nSubject: One\r\n\r\n")
    other = envelope("From: a@example.com\r\nSubject: Two\r\n\r\n")
    huge = envelope(f"Message-ID: <{'x' * 9000}@example.com>\r\n\r\n")
    assert bare.message_id == envelope("From: a@example.com\r\nSubject: One\r\n\r\n").message_id
    assert len({bare.message_id, other.message_id, huge.message_id}) == 3
    assert all(len(e.message_id) < 100 for e in (bare, other, huge))


def test_it_is_off_by_default_and_odd_folder_names_are_refused() -> None:
    assert not Settings().jobops_mail_enabled
    assert SECRET not in repr(settings())
    for folder in ("", 'IN"BOX', "a\r\nLOGOUT", "a\\b"):
        with pytest.raises(ValidationError):
            settings(jobops_mail_folder=folder)


def test_the_check_is_scheduled_every_hour() -> None:
    """Also with the mailbox in .env switched off: users connect their own (JOB-147)."""
    assert not get_settings().jobops_mail_enabled
    registry: Any = worker.app.periodic_registry
    found = [t.cron for t in registry.periodic_tasks.values() if t.periodic_id == "mail"]
    assert found == ["10 * * * *"]


@pytest.mark.anyio
async def test_a_starting_worker_queues_one_check() -> None:
    connector = InMemoryConnector()
    with worker.app.replace_connector(connector):
        assert [await worker.maybe_check_mail() for _ in range(2)] == [True, False]
    assert [j["task_name"] for j in connector.jobs.values()] == ["mail.check"]


def test_the_command_says_what_to_do_next(
    db: Engine,
    server: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr("jobops.db.make_engine", lambda: db)
    monkeypatch.setattr(mailbox, "get_settings", lambda: settings(jobops_mail_enabled=False))
    server.add(1)
    assert mailbox.main(["check"]) == 0
    out = capsys.readouterr().out
    assert "1 new" in out
    assert "JOBOPS_MAIL_ENABLED=true" in out
    monkeypatch.setattr(mailbox, "get_settings", lambda: settings(jobops_mail_host=""))
    assert mailbox.main(["check"]) == 1
    assert "JOBOPS_MAIL_HOST" in capsys.readouterr().err


# --- matching (JOB-118) ---


@pytest.fixture
def jobs(db: Engine) -> Iterator[dict[str, int]]:
    """Two jobs at Example Corp and one at Sample Data, as posting ids by title."""

    def wipe() -> None:
        with Session(db) as s:
            for table in (Application, Posting, Profile):
                s.execute(delete(table))
            s.commit()

    wipe()
    sync_profiles(db, [EXAMPLE])
    titles = {"Backend Engineer": "Example Corp", "SRE": "Example Corp", "QA": "Sample Data"}
    store_postings(
        db,
        [
            NormalizedPosting(
                source="greenhouse",
                external_id=title,
                company=company,
                title=title,
                apply_url="https://boards.example.com/1",
            )
            for title, company in titles.items()
        ],
    )
    with Session(db) as s:
        found = {p.title: p.id for p in s.scalars(select(Posting))}
    yield found
    wipe()


def put(engine: Engine, posting_id: int, stage: Stage = "applied") -> None:
    with Session(engine) as s:
        profile = s.scalars(select(Profile.id)).one()
        change_stage(s, profile, posting_id, stage, datetime.now(UTC))
        s.commit()


def matches(engine: Engine) -> dict[str, list[str]]:
    """Subject -> titles of the jobs it can be about."""
    with Session(engine) as s:
        found: dict[str, list[str]] = {m.subject: [] for m in s.scalars(select(JobEmail))}
        rows = s.execute(
            select(JobEmail.subject, Posting.title)
            .join(JobEmailCandidate, JobEmailCandidate.job_email_id == JobEmail.id)
            .join(Application, Application.id == JobEmailCandidate.application_id)
            .join(Posting, Posting.id == Application.posting_id)
            .order_by(Posting.title)
        )
        for subject, title in rows:
            found[subject].append(title)
    return found


def test_new_messages_are_matched_and_their_text_is_not_kept(
    db: Engine, server: FakeServer, jobs: dict[str, int], caplog: pytest.LogCaptureFixture
) -> None:
    for posting in jobs.values():
        put(db, posting)
    server.add(1, "One", From="hr@examplecorp.com")
    server.texts[1] = b"\r\nAbout the SRE role. Private words.\r\n"
    server.add(2, "Two", From="hr@examplecorp.com")
    server.add(3, "An interview", From="alerts@account.example")
    with caplog.at_level(logging.DEBUG):
        report = check(db, settings())
    assert (report.matched, report.to_choose, report.unmatched) == (1, 1, 1)
    assert matches(db) == {"One": ["SRE"], "Two": ["Backend Engineer", "SRE"], "An interview": []}
    assert {m.kind for m in stored(db)} == {"unclear"}
    assert "Private words" not in caplog.text
    with db.connect() as conn:
        assert not conn.scalar(
            text("SELECT count(*) FROM job_email e WHERE e::text LIKE '%Private words%'")
        )


def test_two_people_each_have_their_own_mail(
    db: Engine, server: FakeServer, jobs: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same message reaches both, and only the one who applied gets it matched (JOB-100)."""
    put(db, jobs["QA"])
    server.add(1, "Your application", From="hr@sampledata.com")
    assert check(db, settings()).matched == 1
    with Session(db) as s:
        s.add(User(name="bela"))
        s.commit()
    monkeypatch.setenv("JOBOPS_USER", "bela")
    get_settings.cache_clear()
    try:
        report = check(db, settings())
        assert (report.new, report.matched, report.unmatched) == (1, 0, 1)
        assert counts(db) == (0, 0)
    finally:
        monkeypatch.delenv("JOBOPS_USER")
        get_settings.cache_clear()
        with Session(db) as s:
            theirs = s.scalars(select(JobEmail).join(User).where(User.name == "bela")).all()
            assert [m.subject for m in theirs] == ["Your application"]
            s.execute(delete(User).where(User.name == "bela"))
            s.commit()
    assert matches(db) == {"Your application": ["QA"]}


def test_an_unmatched_message_is_tried_again_once_the_job_is_marked_applied(
    db: Engine, server: FakeServer, jobs: dict[str, int]
) -> None:
    put(db, jobs["QA"], "saved")  # saved is not applied
    server.add(1, "Your application", From="hr@sampledata.com")
    assert check(db, settings()).unmatched == 1
    fetches = len([c for c in server.commands if "BODY.PEEK[]" in c])
    again = check(db, settings())
    assert (again.matched, again.unmatched) == (0, 0)
    assert len([c for c in server.commands if "BODY.PEEK[]" in c]) == fetches  # nothing changed

    put(db, jobs["QA"])
    assert check(db, settings()).matched == 1
    assert matches(db) == {"Your application": ["QA"]}
    put(db, jobs["SRE"])  # a match is not looked at again
    assert check(db, settings()).matched == 0


def test_personal_messages_are_neither_stored_nor_read(
    db: Engine, server: FakeServer, jobs: dict[str, int], caplog: pytest.LogCaptureFixture
) -> None:
    put(db, jobs["QA"])
    server.add(1, "Dinner on Sunday?", From="A Friend <friend@mail.example>")
    server.add(2, "Your bank statement", From="bank@bank.example")
    server.add(3, "Fwd: Holiday photos", From="A Friend <friend@mail.example>")
    server.add(4, "Hello", From="hr@sampledata.com")  # a company applied to
    server.add(5, "Hello", From="no-reply@us.greenhouse-mail.io")  # a job system
    server.add(6, "Your application", From="hr@unknown.example")
    with caplog.at_level(logging.DEBUG):
        assert counts(db) == (3, 0)
        assert counts(db) == (0, 0)
    assert [m.uid for m in stored(db)] == [4, 5, 6]
    read = {c.split()[2] for c in server.commands if "BODY.PEEK[]" in c}
    assert read == {"3", "4", "5", "6"}  # 3 only to see who sent it first
    for private in ("Dinner", "bank", "Holiday", "friend"):
        assert private not in caplog.text


def test_a_company_applied_to_also_sends_other_mail(
    db: Engine, server: FakeServer, jobs: dict[str, int]
) -> None:
    put(db, jobs["QA"])
    server.add(1, "What's new this month", From="Sample Data <noreply@email.sampledata.com>")
    server.add(2, "A note for you", From="Sample Data <noreply@email.sampledata.com>")
    server.texts[2] = b"\r\nOur app is faster now. Try it today.\r\n"
    server.add(3, "A note for you", From="Sample Data <noreply@email.sampledata.com>")
    server.texts[3] = b"\r\nWe have reviewed your application.\r\n"
    report = check(db, settings())
    assert (report.new, report.matched, report.other) == (2, 1, 1)
    # Only its place is kept, so that it is not read again
    other = stored(db)[0]
    assert (other.uid, other.kind, other.sender, other.subject) == (2, "other", "", "")
    assert not any(c.startswith("UID FETCH 1 ") for c in server.commands if "BODY.PEEK[]" in c)
    put(db, jobs["SRE"])
    assert check(db, settings()).other == 0


def test_an_acknowledgement_goes_to_the_job_applied_to_at_that_time(
    db: Engine, server: FakeServer, jobs: dict[str, int]
) -> None:
    for title, ago in (("SRE", timedelta(minutes=10)), ("Backend Engineer", timedelta(days=4))):
        with Session(db) as s:
            key = s.scalars(select(Profile.id)).one()
            change_stage(s, key, jobs[title], "applied", ARRIVED - ago)
            s.commit()
    server.add(1, "Thank you for applying", From="hr@examplecorp.com")
    server.add(2, "Interview", From="hr@examplecorp.com")
    server.texts[2] = b"\r\nWe would like to invite you to an interview.\r\n"
    check(db, settings())
    assert [m.kind for m in stored(db)] == ["received", "interview"]
    assert matches(db) == {
        "Thank you for applying": ["SRE"],
        "Interview": ["Backend Engineer", "SRE"],  # changes a job, so the person says which
    }


def test_a_company_email_from_before_the_job_was_marked_applied_is_found_later(
    db: Engine, server: FakeServer, jobs: dict[str, int]
) -> None:
    server.add(1, "Hello", From="hr@sampledata.com")
    assert counts(db) == (0, 0)  # nothing says yet that it is about a job
    put(db, jobs["QA"])
    assert check(db, settings()).matched == 1


def test_a_message_forwarded_by_hand_is_stored_as_the_companys(
    db: Engine, server: FakeServer, jobs: dict[str, int]
) -> None:
    put(db, jobs["QA"])
    server.add(1, "Fwd: Interview", From="Me <me@mail.example>")
    server.texts[1] = (
        b"Content-Type: text/html\r\n\r\n<div>---------- Forwarded message ---------<br>"
        b"From: <b>Sample Data</b> &lt;hr@sampledata.com&gt;<br>Subject: Interview<br></div>"
    )
    assert check(db, settings()).matched == 1
    assert stored(db)[0].sender == "Sample Data <hr@sampledata.com>"
    assert matches(db) == {"Interview": ["QA"]}


def test_what_a_message_means_is_stored_also_for_one_from_before(
    db: Engine, server: FakeServer, jobs: dict[str, int]
) -> None:
    put(db, jobs["QA"])
    server.add(1, "Update", From="hr@sampledata.com")
    server.texts[1] = b"\r\nThis position has been filled.\r\n"
    check(db, settings())
    assert stored(db)[0].kind == "rejection"
    with Session(db) as s:  # matched before there were kinds
        s.execute(update(JobEmail).values(kind=None))
        s.commit()
    assert check(db, settings()).matched == 1
    assert stored(db)[0].kind == "rejection"
    assert matches(db) == {"Update": ["QA"]}


def test_removing_a_job_from_the_tracker_removes_its_match(
    db: Engine, server: FakeServer, jobs: dict[str, int]
) -> None:
    put(db, jobs["QA"])
    server.add(1, "Hello", From="hr@sampledata.com")
    check(db, settings())
    with Session(db) as s:
        s.execute(delete(Application))
        s.commit()
    assert matches(db) == {"Hello": []}


def test_the_plain_text_part_is_used_and_attachments_are_not() -> None:
    raw = (
        b"Content-Type: multipart/mixed; boundary=X\r\n\r\n"
        b"--X\r\nContent-Type: text/html\r\n\r\n<p>As HTML</p>\r\n"
        b"--X\r\nContent-Type: text/plain; charset=no-such\r\n\r\nAs text\r\n"
        b"--X\r\nContent-Type: text/plain\r\nContent-Disposition: attachment\r\n\r\nFile\r\n"
        b"--X--\r\n"
    )
    assert mailbox.message_text(raw).strip() == "As text"
    cut_off = raw[: raw.index(b"--X\r\nContent-Type: text/plain; charset")]
    assert mailbox.message_text(cut_off).strip() == "As HTML"


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"\xff\xfe\x00",
        b"Content-Type: multipart/mixed\r\n\r\nno boundary",
        b"Content-Type: text/plain; charset*=bad''%ff\r\n\r\nhello",
        b"Content-Transfer-Encoding: base64\r\n\r\n!!!!",
        b"Content-Disposition: \xff\r\nContent-Type: \xff/\xff\r\n\r\nx",
        b"Content-Type: message/rfc822\r\n\r\nSubject: inner\r\n\r\ninner text",
    ],
)
def test_any_message_can_be_read(raw: bytes) -> None:
    assert isinstance(mailbox.message_text(raw), str)
