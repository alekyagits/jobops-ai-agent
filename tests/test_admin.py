"""The admin role, requests to join and closed accounts (JOB-128). No email leaves here."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select, text, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from authenticator import SECRET_KEY
from jobops import accounts, joining
from jobops.accounts import (
    AccountError,
    GoogleAccount,
    find_key,
    invite,
    new_key,
    set_admin,
    uninvite,
)
from jobops.db.models import (
    AccessRequest,
    AccountEvent,
    Authenticator,
    Posting,
    PostingSource,
    SignInTry,
    User,
    UserPassword,
)
from jobops.retention import KEPT_FOR, REQUEST_LASTS, purge
from jobops.second_step import _open, code_at, step_of  # pyright: ignore[reportPrivateUsage]
from jobops.settings import get_settings
from jobops.users import UnknownUser, admin_engine, engine_for, find_user_id
from test_password_sign_in import ASHA, BELA, GOOD, HOME, OTHER, SMTP, TOKEN, Site, in_, refused

CARA = "cara.new@example.com"


@pytest.fixture
def site(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[Site]:
    """Asha is the admin, Bela is invited, and sign-up is open."""

    def wipe() -> None:
        with Session(engine) as s:
            s.execute(update(User).values(closed_at=None))
            s.execute(delete(User).where(User.name != "owner"))
            for table in (SignInTry, AccessRequest, AccountEvent, UserPassword, Authenticator):
                s.execute(delete(table))
            s.execute(update(User).values(email=None, google_sub=None, is_admin=True))
            s.commit()

    wipe()
    invite(engine, "owner", ASHA)
    invite(engine, "bela", BELA)
    values = SMTP | {
        "JOBOPS_SECRET_KEY": SECRET_KEY,
        "JOBOPS_MCP_TOKEN": TOKEN,
        "JOBOPS_APP_URL": HOME,
        "JOBOPS_USER": "owner",
        "JOBOPS_OPEN_SIGN_UP": "true",
        "JOBOPS_GOOGLE_CLIENT_ID": "",
        "JOBOPS_GOOGLE_CLIENT_SECRET": "",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()
    yield Site(engine)
    get_settings.cache_clear()
    wipe()


def enter(site: Site, email: str) -> TestClient:
    """A signed-in browser of someone who was invited."""
    client = site.browser()
    site.sign_up(email)
    assert site.activate(client=client).status_code == 303
    site.now += timedelta(seconds=30)  # the next code
    return client


def code_of(site: Site, name: str) -> str:
    with Session(site.engine) as s:
        app = s.scalars(select(Authenticator).join(User).where(User.name == name)).one()
        return code_at(_open(app.secret), step_of(site.now))


def ask(site: Site, email: str = CARA, password: str = GOOD) -> Any:
    """Sign up as a stranger and use the link."""
    site.sign_up(email, password)
    return site.activate(password)


def request_id(engine: Engine) -> int:
    return joining.waiting(engine)[0].id


def user(engine: Engine, name: str) -> User:
    with Session(engine) as s:
        return s.scalars(select(User).where(User.name == name)).one()


def said(engine: Engine) -> list[tuple[str, str, str]]:
    return [(e.actor, e.action, e.subject) for e in accounts.events(engine)]


# --- who may open the page --------------------------------------------------------------

ACTIONS = ("invite", "bela/remove", "bela/sign-out", "bela/new-phone")


def test_only_an_admin_finds_the_page(site: Site) -> None:
    asha, bela = enter(site, ASHA), enter(site, BELA)
    page = asha.get("/users")
    assert page.status_code == 200 and BELA in page.text
    assert 'href="/users"' in asha.get("/").text and 'href="/users"' not in bela.get("/").text
    assert "waiting</span>" not in asha.get("/").text
    before = said(site.engine)
    assert bela.get("/users").status_code == 404
    for action in (*ACTIONS, "requests/1/accept", "requests/1/refuse"):
        assert bela.post(f"/users/{action}", data={"name": "x"}).status_code == 404, action
        stranger = site.browser().post(f"/users/{action}")
        assert stranger.headers["location"] == "/sign-in"
    assert said(site.engine) == before


def test_another_website_cannot_press_the_buttons(site: Site) -> None:
    asha = enter(site, ASHA)
    for action in ACTIONS:
        answer = asha.post(f"/users/{action}", headers={"Sec-Fetch-Site": "cross-site"})
        assert answer.status_code == 403, action


def test_there_is_no_page_without_sign_in(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in SMTP:
        monkeypatch.setenv(name, "")
    get_settings.cache_clear()
    assert site.browser().get("/users").status_code == 404


# --- asking to join ---------------------------------------------------------------------


def test_a_stranger_waits_until_the_admin_accepts(site: Site) -> None:
    asha = enter(site, ASHA)
    site.sign_up(CARA)
    assert joining.waiting(site.engine) == []  # not before the address is proven
    client = site.browser()
    done = site.activate(client=client)
    assert "Your request is sent" in done.text and "session" not in client.cookies
    assert refused(site.sign_in(CARA)) and not in_(client)

    button = asha.get("/").text.split('<details class="menu">')[1].split("</summary>")[0]
    assert '<b>1<span class="hidden-text"> waiting</span></b>' in button  # seen without opening it
    page = asha.get("/users").text
    assert CARA in page and 'value="cara-new"' in page
    accept = f"/users/requests/{request_id(site.engine)}/accept"
    assert "cara can sign in now" in asha.post(accept, data={"name": "cara"}).text
    assert (site.inbox[-1].to, site.inbox[-1].subject) == (CARA, "Your JobOps account is ready")
    assert "answered already" in asha.post(accept, data={"name": "cara2"}).text

    assert site.sign_in(CARA, client=client).status_code == 303 and in_(client)
    assert client.get("/users").status_code == 404
    assert said(site.engine)[0] == ("owner", "accepted the request", "cara")


def test_a_refused_request_leaves_nothing(site: Site) -> None:
    asha = enter(site, ASHA)
    ask(site)
    mails = len(site.inbox)
    refuse = f"/users/requests/{request_id(site.engine)}/refuse"
    assert "refused" in asha.post(refuse).text
    assert len(site.inbox) == mails and refused(site.sign_in(CARA))
    with Session(site.engine) as s:
        assert s.scalars(select(AccessRequest)).all() == []
    assert all(CARA not in " ".join(line) for line in said(site.engine))


def test_the_link_needs_the_password_from_the_sign_up(site: Site) -> None:
    """Someone types Cara's address; her click alone must not ask in her name."""
    site.sign_up(CARA, OTHER)
    assert refused(site.activate(GOOD)) and joining.waiting(site.engine) == []
    site.now += timedelta(hours=1)
    assert refused(site.activate(OTHER)) and joining.waiting(site.engine) == []


def test_the_page_does_not_tell_who_has_an_account(site: Site) -> None:
    enter(site, ASHA)
    ask(site, "waiting@example.com")
    answers = {
        site.sign_up(email).text.replace(email, "X")
        for email in (ASHA, BELA, CARA, "waiting@example.com")
    }
    assert len(answers) == 1


def test_a_flood_of_requests_is_stopped(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    for _ in range(joining.LINKS_EACH + 2):
        site.sign_up(CARA)
    assert len(site.inbox) == joining.LINKS_EACH
    for n in range(joining.LINKS_ALL + 5):
        site.sign_up(f"someone{n}@example.com")
    assert len(site.inbox) == joining.LINKS_ALL
    site.sign_up(BELA)  # invited people do not notice
    assert site.inbox[-1].to == BELA

    site.now += timedelta(minutes=20)
    ask(site)
    monkeypatch.setattr(joining, "MOST_WAITING", 1)
    mails = len(site.inbox)
    site.sign_up("late@example.com")
    assert len(site.inbox) == mails


def test_with_sign_up_closed_only_invited_people_get_an_email(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JOBOPS_OPEN_SIGN_UP", "false")
    get_settings.cache_clear()
    site.sign_up(CARA)
    assert site.inbox == []
    google = GoogleAccount("id-of-cara", "cara@gmail.com", by_google=True)
    assert not joining.ask_with_google(site.engine, google, site.now)


def test_a_google_account_can_ask_too(site: Site) -> None:
    cara = GoogleAccount("id-of-cara", "Cara@gmail.com", by_google=True)
    assert joining.ask_with_google(site.engine, cara, site.now)
    assert joining.ask_with_google(site.engine, cara, site.now)  # twice is one request
    assert [w.email for w in joining.waiting(site.engine)] == ["cara@gmail.com"]
    assert accounts.find_invited(site.engine, cara) is None
    joining.accept(site.engine, request_id(site.engine), "cara", "owner", site.now)
    assert accounts.find_invited(site.engine, cara) == user(site.engine, "cara").id
    # An address that Google does not hand out proves nothing
    other = GoogleAccount("id-of-dan", "dan@example.com", by_google=False)
    assert not joining.ask_with_google(site.engine, other, site.now)


def test_a_wrong_name_keeps_the_request(site: Site) -> None:
    asha = enter(site, ASHA)
    ask(site)
    accept = f"/users/requests/{request_id(site.engine)}/accept"
    assert "is taken" in asha.post(accept, data={"name": "bela"}).text
    assert "lowercase" in asha.post(accept, data={"name": "Cara C"}).text
    assert len(joining.waiting(site.engine)) == 1


# --- removing access, and coming back ---------------------------------------------------


def test_removing_access_needs_the_code_and_ends_everything(site: Site) -> None:
    asha, bela = enter(site, ASHA), enter(site, BELA)
    key = new_key(site.engine, "bela")
    assert "wrong" in asha.post("/users/bela/remove", data={"code": "000000"}).text
    assert asha.post("/users/bela/remove").status_code == 400
    assert in_(bela)

    done = asha.post("/users/bela/remove", data={"code": code_of(site, "owner")})
    assert "bela has no access any more" in done.text
    assert not in_(bela) and refused(site.sign_in()) and find_key(site.engine, key) is None
    with pytest.raises(UnknownUser), Session(site.engine) as s:
        find_user_id(s, "bela")
    with pytest.raises(AccountError, match="no access"):
        new_key(site.engine, "bela")
    assert user(site.engine, "bela").email == BELA  # to recognise them


def test_guessing_the_code_is_stopped(site: Site) -> None:
    asha, bela = enter(site, ASHA), enter(site, BELA)
    for _ in range(5):
        asha.post("/users/bela/remove", data={"code": "000000"})
    late = asha.post("/users/bela/remove", data={"code": code_of(site, "owner")})
    assert late.status_code == 429 and in_(bela)


def test_the_same_address_gets_its_data_back(site: Site) -> None:
    asha = enter(site, ASHA)
    before = user(site.engine, "bela").id
    uninvite(site.engine, "bela", now=site.now)
    ask(site, BELA, OTHER)
    page = asha.get("/users").text
    assert "opens it again with its data" in page
    accept = f"/users/requests/{request_id(site.engine)}/accept"
    # Whatever name is sent, it is their own account
    assert "with everything they had" in asha.post(accept, data={"name": "else"}).text
    back = user(site.engine, "bela")
    assert (back.id, back.closed_at) == (before, None)
    assert site.sign_in(BELA, OTHER).status_code == 303
    assert refused(site.sign_in(BELA, GOOD))


def test_another_address_never_gets_the_data(site: Site) -> None:
    uninvite(site.engine, "bela", now=site.now)
    with pytest.raises(AccountError, match="closed account of someone else"):
        invite(site.engine, "bela", CARA)
    ask(site)
    with pytest.raises(AccountError, match="taken"):
        joining.accept(site.engine, request_id(site.engine), "bela", "owner", site.now)
    with pytest.raises(AccountError, match="use its name"):
        invite(site.engine, "cara", BELA)
    assert not invite(site.engine, "bela", BELA)
    assert user(site.engine, "bela").closed_at is None


def test_the_page_cannot_change_an_address(site: Site) -> None:
    asha = enter(site, ASHA)
    answer = asha.post("/users/invite", data={"name": "bela", "email": CARA})
    assert answer.status_code == 400 and "is taken" in answer.text
    assert user(site.engine, "bela").email == BELA
    assert "is invited" in asha.post("/users/invite", data={"name": "cara", "email": CARA}).text
    assert site.inbox[-1].to == CARA


def test_a_new_authenticator_and_signing_out(site: Site) -> None:
    asha, bela = enter(site, ASHA), enter(site, BELA)
    assert "signed out of 1 browser" in asha.post("/users/bela/sign-out").text
    assert not in_(bela)
    assert asha.post("/users/bela/new-phone", data={"code": "1"}).status_code == 400
    done = asha.post("/users/bela/new-phone", data={"code": code_of(site, "owner")})
    assert "connects a new authenticator" in done.text
    with Session(site.engine) as s:
        assert s.get(Authenticator, user(site.engine, "bela").id) is None


# --- admins -----------------------------------------------------------------------------


def test_there_is_always_an_admin(site: Site) -> None:
    asha = enter(site, ASHA)
    with pytest.raises(AccountError, match="only admin"):
        set_admin(site.engine, "owner", False)
    with pytest.raises(AccountError, match="is an admin"):
        uninvite(site.engine, "owner")
    data = {"code": code_of(site, "owner")}
    assert "is an admin" in asha.post("/users/owner/remove", data=data).text
    set_admin(site.engine, "bela", True)
    set_admin(site.engine, "owner", False)
    assert asha.get("/users").status_code == 404  # at once
    uninvite(site.engine, "owner")
    with pytest.raises(AccountError, match="no access"):
        set_admin(site.engine, "owner", True)


def test_the_commands_for_admins(
    site: Site, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(accounts, "make_engine", lambda: site.engine)
    for command, text_ in (("admin", "bela is an admin"), ("not-admin", "bela is no admin")):
        accounts.main([command, "bela"])
        assert text_ in capsys.readouterr().out
    accounts.main(["uninvite", "bela"])
    accounts.main(["list"])
    out = capsys.readouterr().out
    assert "deleted in 60 days" in out and "bela: closed, data kept until" in out
    assert re.search(r"owner: \S+, admin", out)
    assert said(site.engine)[0] == ("a command", "removed access", "bela")


# --- what the page can reach in the database --------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE app_user SET is_admin = true",
        "UPDATE app_user SET email = 'x@example.com' WHERE name = 'bela'",
        "INSERT INTO app_user (name, is_admin) VALUES ('x', true)",
        "DELETE FROM app_user",
        "SELECT secret FROM authenticator",
        "SELECT password_hash FROM user_password",
        "SELECT token_hash FROM user_session",
        "SELECT resume FROM profile",
        "SELECT name FROM profile",
        "SELECT * FROM profile",
        "SELECT * FROM application",
        "SELECT * FROM job_email",
        "SELECT * FROM job_note",
        "SELECT * FROM experience_entry",
        "SELECT * FROM role_resume",
        "DELETE FROM account_event",
        "UPDATE account_event SET actor = 'x'",
    ],
)
def test_the_role_of_the_page_cannot(site: Site, statement: str) -> None:
    with (
        pytest.raises(ProgrammingError, match="permission denied"),
        admin_engine(site.engine).begin() as conn,
    ):
        conn.execute(text(statement))


@pytest.mark.parametrize("table", ["access_request", "account_event"])
def test_people_cannot_read_the_new_tables(site: Site, table: str) -> None:
    with (
        pytest.raises(ProgrammingError, match="permission denied"),
        engine_for(site.engine, user(site.engine, "bela").id).connect() as conn,
    ):
        conn.execute(text(f"SELECT * FROM {table}"))  # noqa: S608


def test_nobody_makes_themself_an_admin(site: Site) -> None:
    with (
        pytest.raises(ProgrammingError, match="permission denied"),
        engine_for(site.engine, user(site.engine, "bela").id).begin() as conn,
    ):
        conn.execute(text("UPDATE app_user SET is_admin = true"))


# --- 60 days later ----------------------------------------------------------------------


def test_a_closed_account_is_deleted_after_its_time(site: Site) -> None:
    bela = user(site.engine, "bela").id
    with Session(site.engine) as s:
        for title, added_by in (("By hand", bela), ("From a company", None)):
            posting = Posting(
                fingerprint=title.ljust(64, "0"),
                company_name="Example Corp",
                title=title,
                apply_url="https://jobs.example.com/1",
            )
            source = "greenhouse" if added_by is None else "manual"
            posting.sources.append(
                PostingSource(source=source, external_id=title, url="https://x", added_by=added_by)
            )
            s.add(posting)
        s.commit()
    uninvite(site.engine, "bela", now=site.now)

    def left() -> set[str]:
        with Session(site.engine) as s:
            names = select(Posting.title).where(Posting.company_name == "Example Corp")
            return set(s.scalars(names)) | set(s.scalars(select(User.name)))

    assert purge(site.engine, now=site.now + KEPT_FOR).accounts == 0
    late = site.now + KEPT_FOR + timedelta(minutes=1)
    assert purge(site.engine, now=late, dry_run=True).accounts == 1
    assert {"bela", "By hand"} <= left()
    assert purge(site.engine, now=late).accounts == 1
    assert left() & {"bela", "By hand", "From a company"} == {"From a company"}
    assert "owner" in left()
    assert all("bela" not in line for line in said(site.engine))
    with Session(site.engine) as s:
        s.execute(delete(Posting).where(Posting.title == "From a company"))
        s.commit()


def test_an_old_request_goes(site: Site) -> None:
    ask(site)
    purge(site.engine, now=site.now + REQUEST_LASTS - timedelta(minutes=1))
    assert len(joining.waiting(site.engine)) == 1
    purge(site.engine, now=site.now + REQUEST_LASTS + timedelta(minutes=1))
    assert joining.waiting(site.engine) == []


@pytest.mark.parametrize(
    ("email", "name"),
    [
        ("bela@example.com", "bela-2"),
        ("Bela.B+jobs@example.com", "bela-b-jobs"),
        ("___@example.com", "user"),
    ],
)
def test_a_name_is_made_from_the_address(email: str, name: str) -> None:
    assert joining.free_name(email, {"bela"}) == name
