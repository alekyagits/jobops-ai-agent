"""Each user's own mailbox, from the page to the hourly check (JOB-147). The mail server is the
made-up one of ``test_mailbox``."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import Session

from jobops import own_mailbox, worker
from jobops.accounts import invite, uninvite
from jobops.db.models import ConnectedMailbox, JobEmail, User
from jobops.mailbox import SignInRefused
from jobops.own_mailbox import NotConnected, check_all, check_one, connect, connected
from jobops.profiles import sync_profiles
from jobops.secret_box import unseal
from jobops.settings import get_settings
from jobops.users import admin_engine, engine_for
from test_admin import enter, user
from test_admin import site as site  # the fixtures
from test_mailbox import EXAMPLE, FakeServer
from test_mailbox import server as server
from test_password_sign_in import ASHA, BELA, Site

APP = "abcdefghijklmnop"  # made up
SHOWN = "abcd efgh ijkl mnop"  # as Google shows it
MAIL = "bela.jobs@gmail.com"
FORM = {"address": MAIL, "password": SHOWN}


@pytest.fixture
def google(server: FakeServer, site: Site) -> Iterator[FakeServer]:
    server.host, server.secret = own_mailbox.HOST, APP
    yield server
    with Session(site.engine) as s:
        s.execute(delete(JobEmail))
        s.execute(delete(ConnectedMailbox))
        s.commit()


def rows(site: Site) -> dict[str, ConnectedMailbox]:
    with Session(site.engine) as s:
        found = s.execute(select(User.name, ConnectedMailbox).join_from(ConnectedMailbox, User))
        return {name: row for name, row in found}


def subjects(site: Site) -> list[tuple[str, str]]:
    with Session(site.engine) as s:
        found = s.execute(
            select(User.name, JobEmail.subject).join_from(JobEmail, User).order_by(User.name)
        )
        return [(name, subject) for name, subject in found]


def refused(server: FakeServer) -> None:
    server.secret = "another password"  # noqa: S105 - made up


def link(site: Site, name: str, address: str = MAIL) -> int:
    id_ = user(site.engine, name).id
    connect(site.engine, id_, address, APP, site.now)
    return id_


# --- the page ---------------------------------------------------------------------------


def test_a_user_connects_and_their_emails_are_read(
    site: Site, google: FakeServer, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    google.add(1, "Your application")
    google.add(2, "Dinner on Friday?", From="friend@gmail.com")
    bela = enter(site, BELA)
    before = bela.get("/mailbox")
    assert (
        "No mailbox is connected" in before.text and before.headers["Cache-Control"] == "no-store"
    )
    assert 'href="/mailbox"' in bela.get("/agent").text  # in the menu

    answer = bela.post("/mailbox", data=FORM | {"address": " Bela.Jobs@Gmail.com "})
    assert answer.status_code == 200 and "Connected." in answer.text and MAIL in answer.text
    assert subjects(site) == [("bela", "Your application")]  # right away, and nothing personal

    row = rows(site)["bela"]
    assert row.address == MAIL and row.checked_at and row.problem is None
    assert APP not in row.password and unseal(row.password) == APP
    page = bela.get("/mailbox").text
    assert "Last read on" in page
    for secret in (APP, SHOWN, row.password):
        assert secret not in answer.text + page + caplog.text
    assert MAIL not in caplog.text and "Your application" not in caplog.text


def test_the_page_suggests_the_address_on_the_resume(
    site: Site, google: FakeServer, tmp_path: Path
) -> None:
    """People often sign in to JobOps with one address and apply for jobs with another."""

    def suggested(client: TestClient) -> str:
        found = re.search(r'name="address" value="([^"]*)"', client.get("/mailbox").text)
        assert found
        return found[1]

    asha, bela = enter(site, ASHA), enter(site, BELA)
    assert suggested(bela) == ""  # not the one she signs in with
    path = tmp_path / "bela.yaml"
    source = EXAMPLE.read_text(encoding="utf-8").replace("id: example", "id: bela", 1)
    path.write_text(source.replace("asha@example.com", "bela.cv@gmail.com"), encoding="utf-8")
    sync_profiles(site.engine, [path], "bela")
    assert suggested(bela) == "bela.cv@gmail.com"
    assert "bela.cv" not in asha.get("/mailbox").text
    bela.post("/mailbox", data=FORM)  # she applies with a third one
    assert suggested(bela) == MAIL


def test_a_refused_sign_in_saves_nothing(site: Site, google: FakeServer) -> None:
    refused(google)
    bela = enter(site, BELA)
    answer = bela.post("/mailbox", data=FORM)
    assert answer.status_code == 400 and "Google refused the sign-in" in answer.text
    assert MAIL in answer.text  # to correct it
    assert APP not in answer.text and SHOWN not in answer.text
    assert not rows(site)


def test_a_failed_change_keeps_the_mailbox_that_works(site: Site, google: FakeServer) -> None:
    bela = enter(site, BELA)
    bela.post("/mailbox", data=FORM)
    refused(google)
    assert bela.post("/mailbox", data=FORM | {"address": "x@gmail.com"}).status_code == 400
    assert rows(site)["bela"].address == MAIL


@pytest.mark.parametrize(
    ("change", "says"),
    [
        ({"address": ""}, "whole address"),
        ({"address": "bela"}, "whole address"),
        ({"address": "a@b.com x"}, "whole address"),
        ({"address": 'a"@b.com'}, "whole address"),
        ({"address": "a@b.com\r\nA1 LOGOUT"}, "whole address"),
        ({"address": "a" * 60 + "@" + "b" * 250 + ".com"}, "whole address"),
        ({"password": ""}, "not an app password"),
        ({"password": "MyOwnPassword123!"}, "not an app password"),
        ({"password": APP + "q"}, "not an app password"),
    ],
)
def test_what_cannot_be_right_is_never_sent(
    site: Site, google: FakeServer, change: dict[str, str], says: str
) -> None:
    with pytest.raises(NotConnected, match=says):
        form = FORM | change
        connect(site.engine, 1, form["address"], form["password"], site.now)
    assert google.commands == [] and not rows(site)


def test_when_gmail_cannot_be_reached_the_page_says_so(site: Site, google: FakeServer) -> None:
    google.drop_on = "EXAMINE"
    answer = enter(site, BELA).post("/mailbox", data=FORM)
    assert answer.status_code == 400 and "could not be reached" in answer.text
    assert not rows(site)


def test_passwords_cannot_be_guessed_here(site: Site, google: FakeServer) -> None:
    refused(google)
    bela = enter(site, BELA)
    codes = [bela.post("/mailbox", data=FORM).status_code for _ in range(own_mailbox.TRIES + 1)]
    assert codes == [400] * own_mailbox.TRIES + [429]
    google.secret = APP
    assert bela.post("/mailbox", data=FORM).status_code == 429  # also the right one
    site.now += timedelta(minutes=16)
    assert bela.post("/mailbox", data=FORM).status_code == 200


def test_disconnecting_deletes_the_password_and_keeps_the_emails(
    site: Site, google: FakeServer
) -> None:
    google.add(1)
    bela = enter(site, BELA)
    bela.post("/mailbox", data=FORM)
    assert "Disconnected" in bela.post("/mailbox/disconnect").text
    assert not rows(site) and len(subjects(site)) == 1
    google.add(2)
    assert check_all(site.engine) == 0


def test_only_the_user_themself_can_change_it(site: Site, google: FakeServer) -> None:
    link(site, "bela")
    stranger: TestClient = site.browser()
    assert stranger.get("/mailbox").headers["location"] == "/sign-in"
    assert stranger.post("/mailbox/disconnect").status_code in (303, 401)
    asha, bela = enter(site, ASHA), enter(site, BELA)
    assert MAIL not in asha.get("/mailbox").text
    asha.post("/mailbox/disconnect")  # only ever her own
    other = {"Sec-Fetch-Site": "cross-site"}
    assert bela.post("/mailbox/disconnect", headers=other).status_code == 403
    assert bela.post("/mailbox", data=FORM, headers=other).status_code == 403
    assert list(rows(site)) == ["bela"]


def test_without_sign_in_there_is_no_page(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("HOST", "USER", "PASSWORD"):
        monkeypatch.setenv(f"JOBOPS_SMTP_{name}", "")
    get_settings.cache_clear()
    assert site.browser().get("/mailbox").status_code == 404


# --- the hourly check -------------------------------------------------------------------


@pytest.mark.parametrize("problem", ["refused", "unreachable", "unreadable"])
def test_a_check_that_fails_says_why_until_one_works(
    site: Site, google: FakeServer, monkeypatch: pytest.MonkeyPatch, problem: str
) -> None:
    id_ = link(site, "bela")
    assert check_one(site.engine, id_)
    read_at = rows(site)["bela"].checked_at
    if problem == "refused":
        refused(google)
    elif problem == "unreachable":
        google.drop_on = "SEARCH"
    else:
        with Session(site.engine) as s:
            s.execute(update(ConnectedMailbox).values(password="from another key"))  # noqa: S106
            s.commit()
    assert check_one(site.engine, id_) is None
    row = rows(site)["bela"]
    assert (row.problem, row.checked_at) == (problem, read_at)
    assert "Not read:" in enter(site, BELA).get("/mailbox").text
    google.secret, google.drop_on = APP, ""
    link(site, "bela")
    assert check_one(site.engine, id_) and rows(site)["bela"].problem is None


@pytest.mark.parametrize("unexpected", [False, True])
def test_one_mailbox_that_fails_does_not_stop_the_others(
    site: Site, google: FakeServer, monkeypatch: pytest.MonkeyPatch, unexpected: bool
) -> None:
    invite(site.engine, "cara", "cara@example.com")
    first = link(site, "bela", "broken@gmail.com")
    link(site, "cara", "cara@gmail.com")
    google.add(1)
    if unexpected:
        real = check_one

        def fails(engine: Any, user_id: int) -> Any:
            if user_id == first:
                raise RuntimeError("a surprise")
            return real(engine, user_id)

        monkeypatch.setattr(own_mailbox, "check_one", fails)
    else:
        with Session(site.engine) as s:
            broken = update(ConnectedMailbox).where(ConnectedMailbox.user_id == first)
            s.execute(broken.values(password="from another key"))  # noqa: S106 - made up
            s.commit()
    assert check_all(site.engine) == 1
    assert subjects(site) == [("cara", "Thank you for applying")]


def test_the_mailbox_in_env_is_read_until_its_user_connects_one(
    site: Site, google: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    values = {"ENABLED": "true", "HOST": google.host, "USER": "env@gmail.com", "PASSWORD": APP}
    for name, value in values.items():
        monkeypatch.setenv(f"JOBOPS_MAIL_{name}", value)
    get_settings.cache_clear()
    link(site, "bela")
    google.add(1)
    assert check_all(site.engine) == 2  # the same email came to both
    assert {name for name, _ in subjects(site)} == {"owner", "bela"}

    link(site, "owner", "asha@gmail.com")
    google.commands.clear()
    check_all(site.engine)
    assert not any("env@gmail.com" in c for c in google.commands)


def test_a_broken_mailbox_in_env_is_only_a_warning(
    site: Site,
    google: FakeServer,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("JOBOPS_MAIL_ENABLED", "true")
    get_settings.cache_clear()
    assert check_all(site.engine) == 0
    assert "JOBOPS_MAIL_HOST" in caplog.text


@pytest.mark.anyio
async def test_the_worker_reads_them(
    site: Site, google: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    link(site, "bela")
    google.add(1)
    monkeypatch.setattr(worker, "engine", lambda: site.engine)
    assert await worker.check_mail(0) == 1


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_a_check_says_nothing_about_a_mailbox_connected_meanwhile(
    site: Site, google: FakeServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    id_ = link(site, "bela")

    def replaced(*_: object) -> None:
        link(site, "bela", "new@gmail.com")
        raise SignInRefused("the old one")

    monkeypatch.setattr(own_mailbox, "read", replaced)
    check_one(site.engine, id_)
    box = connected(site.engine, id_)
    assert box and (box.address, box.problem) == ("new@gmail.com", None)


# --- who can get at it ------------------------------------------------------------------


def test_ending_someones_access_deletes_it(site: Site, google: FakeServer) -> None:
    link(site, "bela")
    uninvite(admin_engine(site.engine), "bela", by="owner")
    assert not rows(site)
    invite(site.engine, "bela", BELA)
    link(site, "bela")
    invite(site.engine, "bela", "someone.else@example.com")  # the name goes to another address
    assert not rows(site)


def test_neither_role_can_read_an_address_or_a_password(site: Site, google: FakeServer) -> None:
    id_ = link(site, "bela")
    for engine in (engine_for(site.engine, id_), admin_engine(site.engine)):
        for column in ("address", "password"):
            with pytest.raises(ProgrammingError, match="permission denied"), engine.begin() as c:
                c.execute(text(f"SELECT {column} FROM connected_mailbox"))  # noqa: S608
    with Session(site.engine) as s:
        assert s.scalar(select(func.count()).select_from(ConnectedMailbox)) == 1
