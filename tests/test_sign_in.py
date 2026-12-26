"""Sign-in with Google, sessions and agent keys (JOB-101). Google is played by the tests."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlsplit

import httpx2 as httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import Engine, delete, select, text, update
from sqlalchemy.orm import Session

from authenticator import CODE_PAGE, SECRET_KEY, key_on, second_step
from jobops import accounts
from jobops.accounts import (
    IDLE,
    LONGEST,
    AccountError,
    cancel_key,
    find_key,
    find_session,
    invite,
    new_key,
    sign_out,
    start_session,
    uninvite,
)
from jobops.db.models import AgentKey, Profile, User, UserSession
from jobops.mcp_server import AGENT_HEADER, create_server, http_app
from jobops.profiles import sync_profiles
from jobops.second_step import code_at, step_of
from jobops.settings import Settings, get_settings
from jobops.telemetry import NoSignInCode
from jobops.web import app as web_app
from jobops.web.jobs import jobs_router

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
OWN = {"Sec-Fetch-Site": "same-origin"}
HOME = "http://127.0.0.1:8000"
CLIENT_ID = "test.apps.googleusercontent.com"
SECRET = "test-client-secret"  # noqa: S105
TOKEN = "test-token-" + "x" * 32
ASHA, BELA = "asha@gmail.com", "bela@gmail.com"


def now() -> datetime:
    return datetime.now(UTC)


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


class Google:
    """Trades a code for an ID token, as the real one does, and checks what it is sent."""

    engine: Engine

    def __init__(self) -> None:
        self.claims: dict[str, Any] = {}
        self.status = 200
        self.down = False
        self.challenge = ""
        self.forms: list[dict[str, str]] = []

    def answer(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("no network")
        assert str(request.url) == "https://oauth2.googleapis.com/token"
        form = dict(parse_qsl(request.content.decode()))
        self.forms.append(form)
        digest = hashlib.sha256(form["code_verifier"].encode()).digest()
        assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == self.challenge
        payload = base64.urlsafe_b64encode(json.dumps(self.claims).encode()).rstrip(b"=")
        body = {"id_token": f"head.{payload.decode()}.signature", "access_token": "unused"}
        return httpx.Response(self.status, json=body)


@pytest.fixture
def google() -> Google:
    return Google()


@pytest.fixture
def users(engine: Engine, tmp_path: Path) -> Iterator[dict[str, int]]:
    """Asha is the first user, Bela the second, each with a profile of their name."""

    def wipe() -> None:
        with Session(engine) as s:
            s.execute(delete(User).where(User.name != "owner"))
            for table in (Profile, UserSession, AgentKey):
                s.execute(delete(table))
            s.execute(update(User).values(email=None, google_sub=None))
            s.commit()

    wipe()
    assert not invite(engine, "owner", ASHA.upper())  # stored in lowercase
    assert invite(engine, "bela", BELA)
    for user, slug in (("owner", "asha"), ("bela", "bela")):
        path = tmp_path / f"{slug}.yaml"
        source = EXAMPLE.read_text(encoding="utf-8")
        path.write_text(source.replace("id: example", f"id: {slug}", 1), encoding="utf-8")
        sync_profiles(engine, [path], user)
    with Session(engine) as s:
        yield {u.name: u.id for u in s.scalars(select(User))}
    wipe()


def switch_on(monkeypatch: pytest.MonkeyPatch, **more: str) -> None:
    values = {
        "JOBOPS_GOOGLE_CLIENT_ID": CLIENT_ID,
        "JOBOPS_GOOGLE_CLIENT_SECRET": SECRET,
        "JOBOPS_MCP_TOKEN": TOKEN,
        "JOBOPS_SECRET_KEY": SECRET_KEY,
        "JOBOPS_USER": "owner",
        "JOBOPS_APP_URL": HOME,
        "JOBOPS_AGENT": "test-agent",
        "JOBOPS_OPEN_SIGN_UP": "false",  # with it on: test_admin.py
    }
    for name, value in (values | more).items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()


@pytest.fixture
def on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    switch_on(monkeypatch)
    yield
    get_settings.cache_clear()


type Browser = Callable[..., TestClient]


@pytest.fixture
def browser(engine: Engine, google: Google, on: None) -> Browser:
    google.engine = engine

    def new(base_url: str = HOME) -> TestClient:
        app = FastAPI()
        app.include_router(jobs_router(engine, google=httpx.MockTransport(google.answer)))
        return TestClient(app, base_url=base_url, headers=OWN, follow_redirects=False)

    return new


def begin(client: TestClient, google: Google, account: str, **claims: Any) -> dict[str, str]:
    """Go to Google and pick an account there; the query it sends the browser back with."""
    there = client.get("/sign-in/google")
    assert there.status_code == 303
    address = urlsplit(there.headers["location"])
    assert address.netloc == "accounts.google.com"
    asked = {k: v[0] for k, v in parse_qs(address.query).items()}
    assert SECRET not in there.headers["location"]
    google.challenge = asked["code_challenge"]
    google.claims = {
        "iss": "https://accounts.google.com",
        "aud": asked["client_id"],
        "sub": f"id-of-{account}",
        "email": account,
        "email_verified": True,
        "nonce": asked["nonce"],
        "exp": (now() + timedelta(hours=1)).timestamp(),
    } | claims
    return {"code": "one-time-code", "state": asked["state"]}


CALLBACK = "/sign-in/google/callback"


def sign_in(client: TestClient, google: Google, account: str, **claims: Any) -> httpx.Response:
    """Both steps, when Google and JobOps accept the first one."""
    session = client.cookies.get("session")
    answer = client.get(CALLBACK, params=begin(client, google, account, **claims))
    if answer.headers.get("location") != CODE_PAGE:
        return answer
    assert client.cookies.get("session") == session  # Google alone opens nothing
    return second_step(client, google.engine)


def in_(client: TestClient) -> bool:
    return client.get("/").status_code == 200


# --- signing in and out -----------------------------------------------------------------


def test_each_google_account_opens_its_own_data(
    browser: Browser, google: Google, users: dict[str, int]
) -> None:
    asha, bela = browser(), browser()
    for client, email in ((asha, ASHA), (bela, BELA)):
        done = sign_in(client, google, email)
        assert (done.status_code, done.headers["location"]) == (303, "/")
        assert client.get("/sign-in").headers["location"] == "/"
    assert asha.get("/?profile=asha").status_code == 200
    assert asha.get("/?profile=bela").status_code == 404
    assert bela.get("/?profile=bela").status_code == 200
    assert bela.get("/?profile=asha").status_code == 404
    page = bela.get("/").text
    menu = page.split('<details class="menu">')[1].split("</details>")[0]
    assert "Sign out" in menu and ">bela<" in menu and "asha" not in page
    assert '<span class="initial" aria-hidden="true">B</span>' in menu
    form = google.forms[0]
    assert form["redirect_uri"] == HOME + CALLBACK and form["client_secret"] == SECRET


def test_signing_out_ends_the_session_on_the_server(
    browser: Browser, google: Google, users: dict[str, int]
) -> None:
    client = browser()
    sign_in(client, google, ASHA)
    cookie = client.cookies["session"]
    assert client.post("/sign-out", headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert in_(client)  # another website cannot do it
    out = client.post("/sign-out")
    assert (out.status_code, out.headers["location"]) == (303, "/sign-in")
    assert "session" not in client.cookies
    client.cookies.set("session", cookie)  # a copy made before
    assert not in_(client)


def test_a_session_ends(engine: Engine, users: dict[str, int]) -> None:
    begun = now()
    token = start_session(engine, users["bela"], begun)
    who = (users["bela"], "bela")
    assert find_session(engine, token, begun + IDLE - timedelta(minutes=1)) == who
    # That visit counts, so it goes on from there
    assert find_session(engine, token, begun + IDLE + timedelta(days=1)) == who
    assert find_session(engine, token, begun + 3 * IDLE) is None  # unused for too long

    at = begun
    while at < begun + LONGEST - timedelta(days=1):  # used every day
        at += timedelta(days=1)
        assert (find_session(engine, token, at) is None) == (at >= begun + LONGEST)
    assert find_session(engine, token, begun + LONGEST) is None


def test_signing_in_replaces_the_session_and_clears_old_ones(
    browser: Browser, engine: Engine, google: Google, users: dict[str, int]
) -> None:
    client = browser()
    start_session(engine, users["owner"], now() - LONGEST)  # long over
    sign_in(client, google, ASHA)
    first = client.cookies["session"]
    sign_in(client, google, BELA)
    assert client.cookies["session"] != first
    assert find_session(engine, first, now()) is None
    with Session(engine) as s:
        assert len(s.scalars(select(UserSession)).all()) == 1


def test_no_token_or_key_is_stored(engine: Engine, users: dict[str, int]) -> None:
    secrets = [start_session(engine, users["bela"], now()), new_key(engine, "bela")]
    with engine.connect() as conn:
        for table in ("user_session", "agent_key"):
            stored = "".join(
                conn.scalars(text(f"SELECT to_jsonb(t)::text FROM {table} t"))  # noqa: S608
            )
            assert stored and not any(secret in stored for secret in secrets)


# --- without a session ------------------------------------------------------------------

#: What a stranger may open; none of it shows anybody's data.
OPEN = {
    "/healthz",
    "/sign-in",
    "/sign-in/google",
    CALLBACK,
    "/sign-out",
    "/sign-up",
    "/sign-in/password",
    CODE_PAGE,
    "/sign-in/activate",
    "/sign-in/forgot",
    "/sign-in/reset",
}


def test_every_page_needs_a_session(
    on: None, engine: Engine, users: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pages come from the app itself, so one added later is tried too."""
    monkeypatch.setattr(web_app, "make_engine", lambda: engine)
    app = web_app.create_app()
    values = {"posting_id": "1", "email_id": "1", "stage": "rejected", "action": "save"}
    tried = 0
    client = TestClient(app, base_url=HOME, headers=OWN, follow_redirects=False)
    for route, methods in app.openapi()["paths"].items():
        path = re.sub(r"{(\w+)}", lambda m: values.get(m[1], "1"), route)
        if route in OPEN:
            continue
        for method in methods:
            for cookie in ("", "made-up", "x" * 43):
                client.cookies.set("session", cookie)
                answer = client.request(method, path)
                assert answer.status_code == 303, (method, path)
                assert answer.headers["location"] == "/sign-in"
                tried += 1
    assert tried > 40
    for path in ("/docs", "/redoc", "/openapi.json", "/mcp", "/anything"):
        assert client.get(path).status_code in (403, 404), path


@pytest.mark.parametrize("headers", [{"HX-Request": "true"}, {"Sec-Fetch-Mode": "cors"}])
def test_a_part_of_a_page_sends_the_whole_page_to_sign_in(
    browser: Browser, users: dict[str, int], headers: dict[str, str]
) -> None:
    answer = browser().get("/", headers=headers)
    assert (answer.status_code, answer.headers["HX-Redirect"]) == (401, "/sign-in")


def test_the_sign_in_page(browser: Browser, users: dict[str, int]) -> None:
    page = browser().get("/sign-in")
    assert page.status_code == 200 and "Continue with Google" in page.text
    assert "Sign out" not in page.text and "Add a job" not in page.text
    # the split screen: the panel beside the form, and the dark mode button only once
    assert 'class="pitch"' in page.text and page.text.count('class="theme"') == 1
    assert "no-store" in page.headers["Cache-Control"]


# --- attacks and mishaps on the way back from Google ------------------------------------


@pytest.mark.parametrize(
    "claims",
    [
        {"iss": "https://evil.example.com"},
        {"aud": "other.apps.googleusercontent.com"},  # made for another website
        {"azp": "other.apps.googleusercontent.com"},
        {"nonce": "of another sign-in"},
        {"nonce": None},
        {"exp": 0},
        {"exp": "never"},
        {"sub": ""},
        {"email": None},
        {"email_verified": False},
        {"email_verified": "true"},
    ],
)
def test_a_token_that_does_not_fit_is_refused(
    browser: Browser, google: Google, users: dict[str, int], claims: dict[str, Any]
) -> None:
    client = browser()
    assert sign_in(client, google, ASHA, **claims).status_code == 400
    assert "session" not in client.cookies and not in_(client)


def test_only_the_browser_that_began_can_finish_and_only_once(
    browser: Browser, google: Google, users: dict[str, int]
) -> None:
    client, victim = browser(), browser()
    answer = begin(client, google, BELA)
    assert victim.get(CALLBACK, params=answer).status_code == 400  # a link sent to someone
    assert client.get(CALLBACK, params=answer | {"state": "x"}).status_code == 400
    assert client.get(CALLBACK, params=answer).status_code == 400  # that used it up
    assert client.get(CALLBACK, params={"state": "", "code": "x"}).status_code == 400
    assert google.forms == [] and not in_(client) and not in_(victim)

    answer = begin(client, google, BELA)
    assert client.get(CALLBACK, params=answer).status_code == 303
    assert client.get(CALLBACK, params=answer).status_code == 400


def test_problems_at_google_are_explained(
    browser: Browser, google: Google, users: dict[str, int]
) -> None:
    client = browser()
    answer = begin(client, google, ASHA)
    refused = client.get(CALLBACK, params={"state": answer["state"], "error": "<b>access_denied"})
    assert refused.status_code == 400 and "<b>access" not in refused.text
    google.down = True
    assert "cannot be reached" in sign_in(client, google, ASHA).text
    google.down, google.status = False, 400
    assert "did not accept" in sign_in(client, google, ASHA).text
    assert not in_(client)


def test_only_invited_accounts_get_in(
    browser: Browser, engine: Engine, google: Google, users: dict[str, int]
) -> None:
    client = browser()
    refused = sign_in(client, google, "stranger@gmail.com")
    assert refused.status_code == 403 and "not invited" in refused.text and not in_(client)
    with Session(engine) as s:
        assert len(s.scalars(select(User)).all()) == 2  # nobody new


def test_the_account_counts_and_not_only_its_address(
    browser: Browser, google: Google, users: dict[str, int]
) -> None:
    assert sign_in(browser(), google, BELA).status_code == 303
    # Another account with this address, such as one that got it later
    assert sign_in(browser(), google, BELA, sub="someone-else").status_code == 403
    # The same account after its address changed
    moved = sign_in(browser(), google, "new@gmail.com", sub=f"id-of-{BELA}")
    assert moved.status_code == 303


def test_an_address_google_does_not_hand_out_is_not_enough(
    browser: Browser, engine: Engine, google: Google, users: dict[str, int]
) -> None:
    invite(engine, "bela", "bela@example.com")
    assert sign_in(browser(), google, "bela@example.com").status_code == 403
    assert sign_in(browser(), google, "bela@example.com", hd="example.com").status_code == 303


def test_nothing_secret_is_logged(
    browser: Browser, google: Google, users: dict[str, int], caplog: pytest.LogCaptureFixture
) -> None:
    client = browser()
    with caplog.at_level(logging.DEBUG, logger="jobops"):
        sign_in(client, google, ASHA)
        sign_in(browser(), google, "stranger@gmail.com")
    said = "".join(str(vars(r)) for r in caplog.records if r.name.startswith("jobops"))
    assert "signed in" in said and "not invited" in said
    for secret in (SECRET, "one-time-code", "@gmail.com", client.cookies["session"]):
        assert secret not in said


def test_the_access_log_does_not_keep_the_code() -> None:
    line = '%s - "%s %s HTTP/%s" %d'
    args = ("127.0.0.1:1", "GET", f"{CALLBACK}?code=one-time-code&state=s", "1.1", 303)
    record = logging.LogRecord("uvicorn.access", 20, "", 0, line, args, None)
    assert NoSignInCode().filter(record)
    assert record.getMessage() == f'127.0.0.1:1 - "GET {CALLBACK} HTTP/1.1" 303'


# --- cookies and addresses --------------------------------------------------------------


def test_the_cookies_on_a_server_are_locked_down(
    monkeypatch: pytest.MonkeyPatch, browser: Browser, google: Google, users: dict[str, int]
) -> None:
    server = "https://jobs.example.org"
    switch_on(monkeypatch, JOBOPS_APP_URL=server, JOBOPS_ALLOWED_HOSTS='["jobs.example.org"]')
    client = browser(server)
    first = client.get(CALLBACK, params=begin(client, google, ASHA))
    code = code_at(key_on(client.get(CODE_PAGE).text), step_of(now()))
    second = client.post(CODE_PAGE, data={"code": code})
    given = first.headers.get_list("set-cookie") + second.headers.get_list("set-cookie")
    cookies = {c.split("=")[0]: c.lower() for c in given}
    assert set(cookies) == {"__Host-session", "__Host-attempt", "__Host-pending"}
    for cookie in cookies.values():
        assert all(x in cookie for x in ("httponly", "samesite=lax", "secure", "path=/"))
        assert "domain" not in cookie
    assert in_(client) and google.forms[0]["redirect_uri"] == server + CALLBACK


def test_localhost_moves_to_the_address_google_knows(
    browser: Browser, users: dict[str, int]
) -> None:
    moved = browser("http://localhost:8000").get("/sign-in/google")
    assert moved.headers["location"] == f"{HOME}/sign-in/google"


@pytest.mark.parametrize(
    ("values", "problem"),
    [
        ({"jobops_google_client_id": CLIENT_ID}, "needs both"),
        ({"jobops_google_client_secret": SECRET}, "needs both"),
        ({"jobops_google_client_id": "not-an-id"}, "pattern"),
        (
            {"jobops_google_client_id": CLIENT_ID, "jobops_google_client_secret": SECRET},
            "JOBOPS_MCP_TOKEN is empty while sign-in is on",
        ),
        (
            {
                "jobops_mcp_token": TOKEN,
                "jobops_app_url": "https://jobs.example.org",
                "jobops_allowed_hosts": ["jobs.example.org"],
            },
            "there is no sign-in",
        ),
        (
            {
                "jobops_mcp_token": TOKEN,
                "jobops_app_url": "http://jobs.example.org",
                "jobops_allowed_hosts": ["jobs.example.org"],
                "jobops_google_client_id": CLIENT_ID,
                "jobops_google_client_secret": SECRET,
            },
            "https://",
        ),
    ],
)
def test_unsafe_settings_stop_the_app_at_start(values: dict[str, Any], problem: str) -> None:
    with pytest.raises(ValidationError, match=problem) as error:
        settings(**values)
    assert SECRET not in str(error.value) and TOKEN not in str(error.value)


def test_without_google_nothing_changes(
    monkeypatch: pytest.MonkeyPatch, browser: Browser, users: dict[str, int]
) -> None:
    switch_on(monkeypatch, JOBOPS_GOOGLE_CLIENT_ID="", JOBOPS_GOOGLE_CLIENT_SECRET="")
    client = browser()
    assert in_(client) and "Sign out" not in client.get("/").text
    for path in ("/sign-in", "/sign-in/google", CALLBACK):
        assert client.get(path).headers["location"] == "/"


# --- agent keys -------------------------------------------------------------------------


def profiles_for(engine: Engine, key: str, token: str = TOKEN) -> tuple[int, str]:
    """What an agent with this key hears when it asks for both profiles."""
    app = http_app(
        create_server(engine, "test-agent"), token=token, find_key=lambda k: find_key(engine, k)
    )
    headers = {"Accept": "application/json, text/event-stream", AGENT_HEADER: "test-agent"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    seen: list[str] = []
    status = 0
    with TestClient(app, base_url=HOME) as client:
        for slug in ("asha", "bela"):
            params = {"name": "get_profile", "arguments": {"profile": slug}}
            call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
            answer = client.post("/mcp", json=call, headers=headers)
            status = answer.status_code
            if status == 200 and not answer.json()["result"].get("isError"):
                seen.append(slug)
    return status, ",".join(seen)


def test_an_agent_reaches_only_the_data_of_its_key(
    engine: Engine, users: dict[str, int], on: None
) -> None:
    assert profiles_for(engine, TOKEN) == (200, "asha")  # belongs to JOBOPS_USER
    first = new_key(engine, "bela")
    assert profiles_for(engine, first) == (200, "bela")
    second = new_key(engine, "bela")
    assert profiles_for(engine, first) == (403, "")
    assert profiles_for(engine, second) == (200, "bela")
    assert cancel_key(engine, "bela") and not cancel_key(engine, "bela")
    assert profiles_for(engine, second) == (403, "")


def test_a_cancelled_key_does_not_fall_back_to_the_first_user(
    engine: Engine, users: dict[str, int], on: None
) -> None:
    """Also where no token is needed, on this computer."""
    key = new_key(engine, "bela")
    assert profiles_for(engine, key, token="") == (200, "bela")
    cancel_key(engine, "bela")
    assert profiles_for(engine, key, token="") == (403, "")
    assert profiles_for(engine, "", token="") == (200, "asha")


# --- the commands -----------------------------------------------------------------------


def test_uninviting_ends_everything_but_keeps_the_data(
    browser: Browser, engine: Engine, google: Google, users: dict[str, int]
) -> None:
    client = browser()
    sign_in(client, google, BELA)
    key = new_key(engine, "bela")
    uninvite(engine, "bela")
    assert not in_(client) and find_key(engine, key) is None
    assert sign_in(client, google, BELA).status_code == 403
    with Session(engine) as s:
        assert s.scalar(select(Profile.slug).where(Profile.user_id == users["bela"])) == "bela"


def test_another_address_replaces_the_account(
    browser: Browser, engine: Engine, google: Google, users: dict[str, int]
) -> None:
    client = browser()
    sign_in(client, google, BELA)
    invite(engine, "bela", BELA)  # the same again changes nothing
    assert in_(client)
    invite(engine, "bela", "bela.new@gmail.com")
    assert not in_(client)
    assert sign_in(client, google, BELA).status_code == 403
    assert sign_in(client, google, "bela.new@gmail.com").status_code == 303
    assert sign_out(engine, "bela") == 1 and not in_(client)


@pytest.mark.parametrize(
    ("name", "email", "problem"),
    [
        ("bela", ASHA, "already signs in as 'owner'"),
        ("Bela B", "x@gmail.com", "NAME"),
        ("bela", "no-address", "EMAIL"),
    ],
)
def test_a_wrong_invite_is_explained(
    engine: Engine, users: dict[str, int], name: str, email: str, problem: str
) -> None:
    with pytest.raises(AccountError, match=problem):
        invite(engine, name, email)


def test_the_command_line(
    engine: Engine,
    users: dict[str, int],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(accounts, "make_engine", lambda: engine)

    def run(*args: str) -> str:
        accounts.main(list(args))
        return capsys.readouterr().out

    assert "a new user" in run("invite", "chan", "chan@gmail.com")
    key = run("new-key", "chan").splitlines()[-1]
    assert find_key(engine, key) is not None
    listed = run("list")
    assert "chan: chan@gmail.com, never signed in" in listed and "has an agent key" in listed
    assert "cancelled" in run("cancel-key", "chan")
    assert "0 browser(s)" in run("sign-out", "chan")
    assert "cannot sign in" in run("uninvite", "chan")
    with pytest.raises(SystemExit, match="no such user"):
        run("sign-out", "nobody")
