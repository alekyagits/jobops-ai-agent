"""Sign up, activate, sign in and reset with a password (JOB-122). No email leaves here."""

from __future__ import annotations

import logging
import re
import smtplib
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from typing import Any, Self

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import Engine, delete, select, text, update
from sqlalchemy.orm import Session

from authenticator import CODE_PAGE, SECRET_KEY, second_step
from jobops import outbox
from jobops.accounts import invite, uninvite
from jobops.credentials import LINK_LASTS, LINKS_PER_HOUR, TRIES, TRIES_WITHIN
from jobops.db.models import EmailLink, SignInTry, User, UserPassword, UserSession
from jobops.outbox import Mail
from jobops.passwords import LONGEST, hash_password, is_password, problem_with
from jobops.settings import Settings, get_settings
from jobops.telemetry import NoSignInCode
from jobops.web.jobs import jobs_router

HOME = "http://127.0.0.1:8000"
OWN = {"Sec-Fetch-Site": "same-origin"}
TOKEN = "test-token-" + "x" * 32
ASHA, BELA = "asha@example.com", "bela@example.com"
GOOD, OTHER = "violin tram pebble", "cactus orbit lantern"
SMTP = {
    "JOBOPS_SMTP_HOST": "smtp.example.com",
    "JOBOPS_SMTP_USER": "jobops@example.com",
    "JOBOPS_SMTP_PASSWORD": "test-app-password",
}
FORMS = ("password", "activate", "forgot", "reset")
LINK = re.compile(r"http://127\.0\.0\.1:8000(/sign-in/\w+)\?token=([\w-]+)")


class Site:
    """The app with a clock to move and an inbox to look into."""

    def __init__(self, engine: Engine) -> None:
        self.now = datetime.now(UTC)
        self.inbox: list[Mail] = []
        self.engine = engine
        self.app = FastAPI()
        self.app.include_router(jobs_router(engine, clock=lambda: self.now, post=self.inbox.append))

    def browser(self) -> TestClient:
        return TestClient(self.app, base_url=HOME, headers=OWN, follow_redirects=False)

    def link(self) -> tuple[str, str]:
        """The page and token in the newest email."""
        found = LINK.search(self.inbox[-1].text)
        assert found, self.inbox[-1].text
        return found[1], found[2]

    def sign_up(self, email: str = BELA, password: str = GOOD) -> Any:
        form = {"email": email, "password": password, "again": password}
        return self.browser().post("/sign-up", data=form)

    def activate(self, password: str = GOOD, client: TestClient | None = None) -> Any:
        page, token = self.link()
        client = client or self.browser()
        return self.finish(client, client.post(page, data={"token": token, "password": password}))

    def finish(self, client: TestClient, answer: Any) -> Any:
        """The code from the app, when the password was right."""
        if answer.headers.get("location") != CODE_PAGE:
            return answer
        assert "session" not in client.cookies  # a password alone opens nothing
        return second_step(client, self.engine, self.now)

    def sign_in(
        self, email: str = BELA, password: str = GOOD, client: TestClient | None = None
    ) -> Any:
        form = {"email": email, "password": password}
        client = client or self.browser()
        return self.finish(client, client.post("/sign-in/password", data=form))

    def forgot(self, email: str = BELA) -> Any:
        return self.browser().post("/sign-in/forgot", data={"email": email})

    def reset(self, password: str = OTHER, again: str | None = None) -> Any:
        page, token = self.link()
        form = {"token": token, "password": password, "again": again or password}
        return self.browser().post(page, data=form)


@pytest.fixture
def site(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    def wipe() -> None:
        with Session(engine) as s:
            s.execute(delete(User).where(User.name != "owner"))
            for table in (UserSession, UserPassword, EmailLink, SignInTry):
                s.execute(delete(table))
            s.execute(update(User).values(email=None, google_sub=None))
            s.commit()

    wipe()
    invite(engine, "owner", ASHA)
    invite(engine, "bela", BELA)
    switches = {
        "JOBOPS_SECRET_KEY": SECRET_KEY,
        "JOBOPS_MCP_TOKEN": TOKEN,
        "JOBOPS_APP_URL": HOME,
        "JOBOPS_USER": "owner",
        "JOBOPS_OPEN_SIGN_UP": "false",  # with it on: test_admin.py
    }
    google = {"JOBOPS_GOOGLE_CLIENT_ID": "", "JOBOPS_GOOGLE_CLIENT_SECRET": ""}
    for name, value in (SMTP | switches | google).items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield Site(engine)
    get_settings.cache_clear()
    wipe()


def in_(client: TestClient) -> bool:
    return client.get("/").status_code == 200


def refused(answer: Any) -> bool:
    return answer.status_code in (400, 429) and "set-cookie" not in answer.headers


# --- the way in -------------------------------------------------------------------------


def test_sign_up_activate_and_sign_in(site: Site) -> None:
    assert "Check your email" in site.sign_up(f" {BELA.upper()} ").text
    assert [m.to for m in site.inbox] == [BELA]
    assert refused(site.sign_in())  # not before the link is used

    page, token = site.link()
    client = site.browser()
    assert "Activate your account" in client.get(page, params={"token": token}).text
    assert client.get(page, params={"token": token}).status_code == 200  # looking uses nothing
    done = site.activate(client=client)
    assert (done.status_code, done.headers["location"]) == (303, "/")
    assert in_(client) and ">bela<" in client.get("/").text

    later = site.browser()
    assert site.sign_in(client=later).status_code == 303 and in_(later)
    assert refused(site.sign_in(password=OTHER))


def test_an_activation_link_works_once_and_not_for_long(site: Site) -> None:
    site.sign_up()
    assert site.activate().status_code == 303
    assert refused(site.activate())
    page, token = site.link()
    assert site.browser().get(page, params={"token": token}).status_code == 400

    invite(site.engine, "bela", "new@example.com")
    site.sign_up("new@example.com")
    site.now += LINK_LASTS
    assert refused(site.activate())


def test_my_click_does_not_open_an_account_somebody_else_made(site: Site) -> None:
    """They sign up with Bela's address and a password they know; Bela gets the email."""
    site.sign_up(password=OTHER)
    assert refused(site.activate(GOOD))  # Bela does not know it, so nothing opens
    assert refused(site.sign_in(password=OTHER))
    # Bela signs up too, and only the password from that link counts
    site.sign_up(password=GOOD)
    assert site.activate(GOOD).status_code == 303
    assert refused(site.sign_in(password=OTHER))


def test_a_link_cannot_be_used_for_something_else(site: Site) -> None:
    site.sign_up()
    _, token = site.link()
    form = {"token": token, "password": OTHER, "again": OTHER}
    assert refused(site.browser().post("/sign-in/reset", data=form))
    site.activate()
    site.forgot()
    _, token = site.link()
    assert refused(
        site.browser().post("/sign-in/activate", data={"token": token, "password": GOOD})
    )
    for made_up in ("", "x" * 43):
        assert refused(site.browser().post("/sign-in/reset", data=form | {"token": made_up}))


# --- a forgotten password ---------------------------------------------------------------


def test_a_reset_ends_every_session_and_the_old_password(site: Site) -> None:
    client = site.browser()
    site.sign_up()
    site.activate(client=client)
    site.forgot()
    assert "not the same" in site.reset(OTHER, again=GOOD).text
    assert "at least 12" in site.reset("short").text
    done = site.reset()
    assert done.status_code == 200 and "new password is saved" in done.text
    assert site.inbox[-1].subject == "Your JobOps password was changed"
    assert not in_(client)
    assert refused(site.sign_in(password=GOOD))
    assert site.sign_in(password=OTHER).status_code == 303


def test_a_reset_link_works_once_and_not_for_long(site: Site) -> None:
    site.sign_up()
    site.activate()
    site.forgot()
    old = site.inbox[-1]
    assert site.reset().status_code == 200
    site.inbox.append(old)
    assert refused(site.reset(GOOD))
    site.forgot()
    site.now += LINK_LASTS
    assert refused(site.reset(GOOD))


# --- what strangers learn ---------------------------------------------------------------


def test_the_answers_do_not_tell_who_has_an_account(site: Site) -> None:
    site.sign_up(ASHA)
    site.activate()
    site.inbox.clear()
    answers: dict[str, list[str]] = {"sign_up": [], "forgot": [], "sign_in": []}
    for email in (ASHA, BELA, "stranger@example.com"):  # an account, an invite, nothing
        for name, answer in (
            ("sign_up", site.sign_up(email)),
            ("forgot", site.forgot(email)),
            ("sign_in", site.sign_in(email, OTHER)),
        ):
            answers[name].append(f"{answer.status_code} {answer.text.replace(email, 'X')}")
    assert all(len(set(same)) == 1 for same in answers.values())
    assert [(m.to, m.subject) for m in site.inbox] == [
        (ASHA, "You already have a JobOps account"),
        (ASHA, "Set a new JobOps password"),
        (BELA, "Activate your JobOps account"),
    ]


def test_an_unknown_address_costs_as_much_work(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    from jobops import credentials

    checked: list[str | None] = []

    def count(password: str, stored: str | None) -> bool:
        checked.append(stored)
        return is_password(password, stored)

    monkeypatch.setattr(credentials, "is_password", count)
    site.sign_in("stranger@example.com")
    assert checked == [None]


def test_guessing_is_stopped(site: Site) -> None:
    site.sign_up()
    site.activate()
    for _ in range(TRIES):
        assert site.sign_in(password=OTHER).status_code == 400
    blocked = site.sign_in()  # the right one, too late
    assert blocked.status_code == 429 and refused(blocked)
    assert refused(site.sign_in(BELA.upper()))  # another way to write it does not help
    assert site.sign_in(ASHA, OTHER).status_code == 400  # others are not affected
    site.now += TRIES_WITHIN
    assert site.sign_in().status_code == 303
    for _ in range(TRIES):  # a success starts the count again
        assert site.sign_in(password=OTHER).status_code == 400


def test_guessing_the_password_of_a_link_is_stopped(site: Site) -> None:
    site.sign_up()
    for _ in range(TRIES):
        assert site.activate(OTHER).status_code == 400
    assert site.activate(GOOD).status_code == 429


def test_an_inbox_cannot_be_flooded(site: Site) -> None:
    for _ in range(LINKS_PER_HOUR + 3):
        assert site.sign_up().status_code == 200
    assert len(site.inbox) == LINKS_PER_HOUR
    site.now += timedelta(hours=1)
    site.sign_up()
    assert len(site.inbox) == LINKS_PER_HOUR + 1


def test_a_form_from_another_website_is_refused(site: Site) -> None:
    client = site.browser()
    for page in ("/sign-up", *(f"/sign-in/{x}" for x in FORMS)):
        answer = client.post(page, data={}, headers={"Sec-Fetch-Site": "cross-site"})
        assert answer.status_code == 403, page
        assert client.post(page, content=b"x" * 20_000).status_code == 413, page


@pytest.mark.parametrize("page", ["/sign-in", "/sign-up", "/sign-in/forgot", "/sign-in/activate"])
def test_the_pages_share_the_split_screen(site: Site, page: str) -> None:
    text = site.browser().get(page).text
    assert 'class="pitch"' in text and text.count('class="theme"') == 1
    # still, and without a pause button that does nothing, until the script has run
    assert "data-motion" not in text and 'class="motion" type="button" hidden' in text


def test_text_from_the_form_is_not_html(site: Site) -> None:
    bad = '"><script>x</script>@example.com'
    assert "<script>x" not in site.sign_up(bad).text
    assert "<script>x" not in site.sign_in(bad).text
    page = site.browser().get("/sign-in/activate", params={"token": bad})
    assert page.status_code == 400 and "<script>x" not in page.text


# --- invites ----------------------------------------------------------------------------


@pytest.mark.parametrize("change", ["uninvite", "another address"])
def test_without_the_invite_the_password_is_gone(site: Site, change: str) -> None:
    client = site.browser()
    site.sign_up()
    site.activate(client=client)
    site.forgot()
    if change == "uninvite":
        uninvite(site.engine, "bela")
    else:
        invite(site.engine, "bela", "new@example.com")
    assert not in_(client)
    assert refused(site.sign_in()) and refused(site.sign_in("new@example.com"))
    assert refused(site.reset())


# --- what is stored and logged ----------------------------------------------------------


def test_nothing_secret_is_stored_or_logged(site: Site, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger="jobops"):
        site.sign_up()
        _, first = site.link()
        with site.engine.connect() as conn:
            stored = "".join(conn.scalars(text("SELECT to_jsonb(t)::text FROM email_link t")))
        site.activate()
        site.sign_in(password=OTHER)
        site.forgot()
        _, second = site.link()
    with site.engine.connect() as conn:
        for table in ("user_password", "email_link", "sign_in_try"):
            stored += "".join(
                conn.scalars(text(f"SELECT to_jsonb(t)::text FROM {table} t"))  # noqa: S608
            )
    said = "".join(str(vars(r)) for r in caplog.records if r.name.startswith("jobops"))
    assert "scrypt$" in stored and "account activated" in said
    for secret in (GOOD, OTHER, first, second, BELA):
        assert secret not in stored
        assert secret not in said


def test_the_access_log_does_not_keep_links() -> None:
    for page in ("/sign-in/activate", "/sign-in/reset"):
        args = ("127.0.0.1:1", "GET", f"{page}?token=secret", "1.1", 200)
        record = logging.LogRecord("uvicorn.access", 20, "", 0, '%s "%s %s %s" %d', args, None)
        assert NoSignInCode().filter(record)
        assert "secret" not in record.getMessage() and page in record.getMessage()


@pytest.mark.parametrize(
    "password",
    [
        "",
        "elevenchars",
        "aaaaaaaaaaaaaaaa",
        "Password1234!",
        "P@ssword2026",
        "123456789012",
        "qwertyuiop123",
        "iloveyou2026!!",
        "belaexample1234",
        BELA + "!",
        "x y" * LONGEST,
    ],
)
def test_an_easy_password_is_refused(password: str) -> None:
    assert problem_with(password, "belaexample@example.com" if "belaex" in password else BELA)


@pytest.mark.parametrize("password", [GOOD, OTHER, "Tr7#kQ9!mZ2p", "பாடல் மழை காற்று", "ü" + GOOD])
def test_a_good_password_is_taken(password: str) -> None:
    assert problem_with(password, BELA) == ""
    stored = hash_password(password)
    assert is_password(password, stored) and not is_password(password + "x", stored)
    assert stored != hash_password(password)  # each has its own salt
    assert not is_password(password, None)


def test_two_ways_to_type_a_letter_are_the_same_password() -> None:
    assert is_password("u\u0308" + GOOD, hash_password("\u00fc" + GOOD))


# --- the emails -------------------------------------------------------------------------


class Server:
    """Stands in for ``smtplib.SMTP_SSL``."""

    sent: list[EmailMessage]
    problem: Exception | None = None

    def __init__(self, host: str, port: int, **more: Any) -> None:
        assert (host, port) == ("smtp.example.com", 465)
        assert more["context"].check_hostname and more["timeout"]

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        return None

    def login(self, user: str, password: str) -> None:
        assert (user, password) == ("jobops@example.com", "test-app-password")
        if self.problem:
            raise self.problem

    def send_message(self, message: EmailMessage) -> None:
        self.sent.append(message)


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> type[Server]:
    Server.sent, Server.problem = [], None
    monkeypatch.setattr(smtplib, "SMTP_SSL", Server)
    return Server


def test_an_email_is_sent(site: Site, server: type[Server]) -> None:
    assert outbox.send(Mail(BELA, "Hello", "Text\n"))
    message = server.sent[0]
    assert (message["To"], message["From"]) == (BELA, "JobOps <jobops@example.com>")
    assert message.get_content() == "Text\n"


@pytest.mark.parametrize(
    "problem",
    [OSError("no network"), smtplib.SMTPAuthenticationError(535, b"for bela@example.com")],
)
def test_an_email_that_fails_is_logged_without_the_address(
    site: Site, server: type[Server], problem: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    server.problem = problem
    assert not outbox.send(Mail(BELA, "Hello", "Text"))
    said = "".join(str(vars(r)) for r in caplog.records)
    assert type(problem).__name__ in said and BELA not in said


def test_an_address_cannot_add_lines_to_an_email(site: Site, server: type[Server]) -> None:
    assert not outbox.send(Mail("a@example.com\nBcc: b@example.com", "Hello", "Text"))
    assert server.sent == []


# --- switched on or off -----------------------------------------------------------------


def test_each_way_to_sign_in_can_be_off(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    def page() -> str:
        get_settings.cache_clear()
        return site.browser().get("/sign-in").text

    assert "JobOps password" in page() and "Google" not in page()
    monkeypatch.setenv("JOBOPS_GOOGLE_CLIENT_ID", "test.apps.googleusercontent.com")
    monkeypatch.setenv("JOBOPS_GOOGLE_CLIENT_SECRET", "test")
    assert "JobOps password" in page() and "Continue with Google" in page()
    for name in SMTP:
        monkeypatch.setenv(name, "")
    assert "JobOps password" not in page() and "Continue with Google" in page()
    assert site.browser().get("/sign-up").status_code == 404
    assert site.sign_in().status_code == 404


def test_half_a_mail_server_stops_the_app_at_start() -> None:
    with pytest.raises(ValidationError, match="emails need"):
        Settings(
            _env_file=None,  # pyright: ignore[reportCallIssue]
            jobops_smtp_host="smtp.example.com",
        )


def test_the_role_for_people_cannot_read_passwords(site: Site) -> None:
    from sqlalchemy.exc import ProgrammingError

    from jobops.users import engine_for

    with Session(site.engine) as s:
        user_id = s.scalars(select(User.id).where(User.name == "bela")).one()
    with (
        pytest.raises(ProgrammingError, match="permission denied"),
        engine_for(site.engine, user_id).connect() as conn,
    ):
        conn.execute(text("SELECT * FROM user_password"))
