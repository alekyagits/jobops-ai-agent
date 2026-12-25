"""The code from an authenticator app at every sign-in (JOB-123)."""

from __future__ import annotations

import base64
import html
import logging
import re
import subprocess
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, func, select, text
from sqlalchemy.orm import Session

from authenticator import CODE_PAGE, SECRET_KEY, key_on
from jobops import accounts, second_step
from jobops.accounts import invite, sign_out, uninvite
from jobops.credentials import TRIES_WITHIN
from jobops.db.models import Authenticator, BackupCode, PendingSignIn, SignInTry, User
from jobops.second_step import BACKUP_CODES, CODE_TRIES, PENDING_LASTS, app_link, code_at, step_of
from jobops.settings import get_settings
from jobops.web.jobs import jobs_router

HOME = "http://127.0.0.1:8000"
OWN = {"Sec-Fetch-Site": "same-origin"}
STEP = timedelta(seconds=30)
BELA = "bela@example.com"


class Phone:
    """Bela with a clock, an authenticator app and any number of browsers."""

    def __init__(self, engine: Engine, user_id: int) -> None:
        self.engine, self.user_id = engine, user_id
        self.now = datetime.now(UTC)
        self.secret = ""
        self.app = FastAPI()
        self.app.include_router(jobs_router(engine, clock=lambda: self.now))

    def browser(self) -> TestClient:
        """After the right password, before the code."""
        client = TestClient(self.app, base_url=HOME, headers=OWN, follow_redirects=False)
        client.cookies.set("pending", second_step.begin(self.engine, self.user_id, self.now))
        return client

    def code(self, steps: int = 0) -> str:
        return code_at(self.secret, step_of(self.now) + steps)

    def send(self, code: str, client: TestClient | None = None) -> Any:
        return (client or self.browser()).post(CODE_PAGE, data={"code": code})

    def connect(self, client: TestClient | None = None) -> list[str]:
        """Scan and confirm; the backup codes shown."""
        client = client or self.browser()
        self.secret = key_on(client.get(CODE_PAGE).text)
        shown = self.send(self.code(), client)
        assert shown.status_code == 200, shown.text
        self.now += STEP
        return re.findall(r"<li>([a-z0-9-]+)</li>", shown.text)


@pytest.fixture
def phone(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[Phone]:
    invite(engine, "bela", BELA)
    values = {
        "JOBOPS_SECRET_KEY": SECRET_KEY,
        "JOBOPS_MCP_TOKEN": "test-token-" + "x" * 32,
        "JOBOPS_GOOGLE_CLIENT_ID": "test.apps.googleusercontent.com",
        "JOBOPS_GOOGLE_CLIENT_SECRET": "test",
        "JOBOPS_APP_URL": HOME,
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    with Session(engine) as s:
        user_id = s.scalars(select(User.id).where(User.name == "bela")).one()
    yield Phone(engine, user_id)
    get_settings.cache_clear()
    with Session(engine) as s:
        s.execute(delete(User).where(User.name == "bela"))
        s.execute(delete(SignInTry))
        s.commit()


def in_(client: TestClient) -> bool:
    return client.get("/").status_code == 200


def refused(answer: Any) -> bool:
    cookies = "".join(answer.headers.get_list("set-cookie"))
    return answer.status_code in (400, 429) and "session=" not in cookies


# --- the codes themselves ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("at", "code"),
    # Appendix B of RFC 6238, the last 6 digits
    [(59, "287082"), (1111111109, "081804"), (1234567890, "005924"), (20000000000, "353130")],
)
def test_the_codes_are_the_ones_of_the_standard(at: int, code: str) -> None:
    secret = base64.b32encode(b"12345678901234567890").decode()
    assert code_at(secret, step_of(datetime.fromtimestamp(at, UTC))) == code


def test_the_qr_code_says_whose_it_is() -> None:
    link = app_link("ABCD", "a&b=c@example.com")
    assert link == "otpauth://totp/JobOps:a%26b%3Dc%40example.com?secret=ABCD&issuer=JobOps"


# --- the way in -------------------------------------------------------------------------


def test_connect_an_app_and_sign_in_with_its_codes(phone: Phone) -> None:
    client = phone.browser()
    assert not in_(client)
    page = client.get(CODE_PAGE)
    assert "<svg" in page.text and "no-store" in page.headers["Cache-Control"]
    assert key_on(client.get(CODE_PAGE).text) == key_on(page.text)  # opening it again is fine
    codes = phone.connect(client)
    assert len(set(codes)) == BACKUP_CODES and in_(client)

    later = phone.browser()
    page = later.get(CODE_PAGE)
    assert "<svg" not in page.text.partition("<main>")[2] and phone.secret not in page.text
    done = phone.send(f" {phone.code()[:3]} {phone.code()[3:]} ", later)  # as apps show it
    assert (done.status_code, done.headers["location"]) == (303, "/")
    assert in_(later)
    ended = [c for c in done.headers.get_list("set-cookie") if c.startswith("pending=")]
    assert len(ended) == 1 and "Max-Age=0" in ended[0]


def test_the_first_step_alone_opens_nothing(phone: Phone) -> None:
    phone.connect()
    client = phone.browser()
    client.cookies.set("session", client.cookies["pending"])  # used as if it were a session
    assert not in_(client)
    client.cookies.delete("session")
    assert client.get("/tracker").headers["location"] == "/sign-in"


def test_without_the_first_step_there_is_no_second(phone: Phone) -> None:
    phone.connect()
    client = TestClient(phone.app, base_url=HOME, headers=OWN, follow_redirects=False)
    assert client.get(CODE_PAGE).headers["location"] == "/sign-in"
    for made_up in ("", "x" * 43):
        client.cookies.set("pending", made_up)
        assert refused(phone.send(phone.code(), client))


# --- attacks ----------------------------------------------------------------------------


def test_a_code_works_once(phone: Phone) -> None:
    """Somebody who saw the code being typed is too late, also in the same half minute."""
    phone.connect()
    code = phone.code()
    assert phone.send(code).status_code == 303
    assert refused(phone.send(code))
    assert refused(phone.send(phone.code(-1)))  # an older one neither
    phone.now += STEP
    assert phone.send(phone.code()).status_code == 303


def test_a_code_sent_twice_at_once_works_once(phone: Phone) -> None:
    phone.connect()
    code = phone.code()
    tokens = [second_step.begin(phone.engine, phone.user_id, phone.now) for _ in range(4)]

    def send(token: str) -> object:
        return second_step.finish(phone.engine, token, code, phone.now)

    with ThreadPoolExecutor(4) as pool:
        done = list(pool.map(send, tokens))
    assert sum(d is not None for d in done) == 1


@pytest.mark.parametrize(("steps", "works"), [(-2, False), (-1, True), (1, True), (2, False)])
def test_a_clock_may_be_a_little_off(phone: Phone, steps: int, works: bool) -> None:
    phone.connect()
    phone.now += 10 * STEP
    assert (phone.send(phone.code(steps)).status_code == 303) == works


def test_guessing_is_stopped_also_with_new_sign_ins(phone: Phone) -> None:
    phone.connect()
    wrong = "000000" if phone.code() != "000000" else "111111"
    for _ in range(CODE_TRIES):
        assert phone.send(wrong).status_code == 400  # each after the password again
    assert phone.send(phone.code()).status_code == 429
    phone.now += TRIES_WITHIN
    assert phone.send(phone.code()).status_code == 303


@pytest.mark.parametrize("code", ["", "12345", "1234567", "abc", "٣" * 6, "'; --", "x" * 5000])
def test_odd_codes_are_refused(phone: Phone, code: str) -> None:
    phone.connect()
    assert refused(phone.send(code))


def test_a_pending_sign_in_does_not_last(phone: Phone) -> None:
    phone.connect()
    client = phone.browser()
    phone.now += PENDING_LASTS
    assert refused(phone.send(phone.code(), client))


def test_an_app_cannot_be_replaced_at_sign_in(phone: Phone) -> None:
    """Two browsers show a QR code; the app that was connected first counts."""
    slow = phone.browser()
    other = key_on(slow.get(CODE_PAGE).text)
    phone.connect()
    assert refused(phone.send(code_at(other, step_of(phone.now)), slow))
    assert not in_(slow)
    assert other not in phone.browser().get(CODE_PAGE).text
    assert phone.send(phone.code()).status_code == 303


def test_a_form_from_another_website_is_refused(phone: Phone) -> None:
    phone.connect()
    client = phone.browser()
    answer = client.post(
        CODE_PAGE, data={"code": phone.code()}, headers={"Sec-Fetch-Site": "cross-site"}
    )
    assert answer.status_code == 403 and not in_(client)


# --- backup codes -----------------------------------------------------------------------


def test_a_backup_code_works_once(phone: Phone) -> None:
    codes = phone.connect()
    client = phone.browser()
    done = phone.send(codes[0].upper().replace("-", " "), client)
    assert f"You have {BACKUP_CODES - 1} left" in done.text and in_(client)
    assert refused(phone.send(codes[0]))
    assert "You have 8 left" in phone.send(codes[1]).text


def test_a_new_phone_after_a_reset(phone: Phone, monkeypatch: pytest.MonkeyPatch) -> None:
    old_codes = phone.connect()
    signed_in, half = phone.browser(), phone.browser()
    phone.send(phone.code(), signed_in)
    monkeypatch.setattr(accounts, "make_engine", lambda: phone.engine)
    accounts.main(["new-phone", "bela"])
    assert not in_(signed_in)
    assert refused(phone.send(phone.code(1), half))
    old = phone.secret
    new_codes = phone.connect()
    assert phone.secret != old and not set(old_codes) & set(new_codes)
    assert refused(phone.send(old_codes[0]))


@pytest.mark.parametrize("change", ["uninvite", "another address", "sign out"])
def test_what_ends_the_authenticator(phone: Phone, change: str) -> None:
    phone.connect()
    phone.browser()
    if change == "uninvite":
        uninvite(phone.engine, "bela")
    elif change == "sign out":
        sign_out(phone.engine, "bela")
    else:
        invite(phone.engine, "bela", "new@example.com")
    with Session(phone.engine) as s:
        left = [s.scalar(select(func.count()).select_from(t)) for t in (Authenticator, BackupCode)]
        assert s.scalar(select(func.count()).select_from(PendingSignIn)) == 0
    assert left == ([1, BACKUP_CODES] if change == "sign out" else [0, 0])


# --- what is stored and logged ----------------------------------------------------------


def test_nothing_secret_is_stored_or_logged(phone: Phone, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="jobops"):
        first = phone.browser()
        codes = phone.connect(first)
        code = phone.code()
        phone.send(code)
        phone.send("000000")
        phone.send(codes[0])
        waiting = phone.browser()
    with phone.engine.connect() as conn:
        stored = "".join(
            "".join(conn.scalars(text(f"SELECT to_jsonb(t)::text FROM {table} t")))  # noqa: S608
            for table in ("authenticator", "backup_code", "pending_sign_in")
        )
    said = "".join(str(vars(r)) for r in caplog.records if r.name.startswith("jobops"))
    assert "authenticator connected" in said and "backup code" in said
    raw = base64.b32decode(phone.secret).hex()
    unused = codes[1]
    pending = waiting.cookies["pending"]
    for secret in (phone.secret, raw, pending, unused, unused.replace("-", "")):
        assert secret not in stored
        assert secret not in said
    assert code not in said and codes[0] not in said


def test_another_secret_key_is_explained_and_opens_nothing(
    phone: Phone, monkeypatch: pytest.MonkeyPatch
) -> None:
    phone.connect()
    monkeypatch.setenv("JOBOPS_SECRET_KEY", base64.urlsafe_b64encode(bytes(32)).decode())
    get_settings.cache_clear()
    client = phone.browser()
    answer = phone.send(phone.code(), client)
    assert answer.status_code == 500 and "reset it" in html.unescape(answer.text)
    assert not in_(client)


def test_the_key_is_made_once_and_not_printed(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("A=1\nJOBOPS_SECRET_KEY=", encoding="utf-8")
    script = Path(__file__).parents[1] / "scripts" / "set_secret_key.py"

    def run() -> str:
        done = subprocess.run(  # noqa: S603
            [sys.executable, str(script)], cwd=tmp_path, check=True, capture_output=True, text=True
        )
        return done.stdout

    said = run()
    made = env.read_text(encoding="utf-8")
    key = made.splitlines()[-1].partition("=")[2]
    assert made.startswith("A=1\nJOBOPS_SECRET_KEY=") and len(base64.urlsafe_b64decode(key)) == 32
    assert key not in said
    assert "already" in run() and env.read_text(encoding="utf-8") == made
