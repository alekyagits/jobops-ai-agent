"""The Agent access page, and the tailor helper of any user (JOB-102)."""

from __future__ import annotations

import logging
import re
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine

from jobops import tailor_helper
from jobops.accounts import cancel_key, find_key, invite, new_key, uninvite
from jobops.credentials import TRIES
from jobops.settings import get_settings
from jobops.tailor_helper import whose
from jobops.tailor_requests import Task
from jobops.users import UnknownUser
from jobops.web.agent import helper_command
from test_admin import code_of, enter, said, user
from test_admin import site as site  # the fixture
from test_password_sign_in import ASHA, BELA, Site


def key_on(page: str) -> str:
    found = re.search(r'class="secret">([\w-]+)<', page)
    assert found, page
    return found[1]


def test_a_user_makes_and_cancels_their_own_key(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    bela = enter(site, BELA)
    assert "You have no key" in bela.get("/agent").text
    made = bela.post("/agent/key", data={"code": code_of(site, "bela")})
    key = key_on(made.text)
    assert made.headers["Cache-Control"] == "no-store"
    assert find_key(site.engine, key) == user(site.engine, "bela").id
    assert key not in caplog.text
    again = bela.get("/agent").text
    assert "You have a key" in again and key not in again  # shown once

    site.now += timedelta(seconds=30)
    second = key_on(bela.post("/agent/key", data={"code": code_of(site, "bela")}).text)
    assert find_key(site.engine, key) is None and find_key(site.engine, second)
    assert "is cancelled" in bela.post("/agent/cancel").text
    assert find_key(site.engine, second) is None
    assert said(site.engine)[:3] == [
        ("bela", "cancelled the agent key", "bela"),
        ("bela", "made an agent key", "bela"),
        ("bela", "made an agent key", "bela"),
    ]


def test_a_key_needs_the_right_code_each_time(site: Site) -> None:
    bela = enter(site, BELA)
    old = new_key(site.engine, "bela")
    for code in ("", "000000"):
        assert bela.post("/agent/key", data={"code": code}).status_code == 400
    code = code_of(site, "bela")
    assert bela.post("/agent/key", data={"code": code}).status_code == 200
    assert bela.post("/agent/key", data={"code": code}).status_code == 400  # used up
    assert find_key(site.engine, old) is None
    statuses = [bela.post("/agent/key", data={"code": "1"}).status_code for _ in range(TRIES + 1)]
    assert statuses[-1] == 429


def test_nobody_else_can_make_or_cancel_a_key(site: Site) -> None:
    key = new_key(site.engine, "bela")
    stranger = site.browser()
    assert stranger.get("/agent").headers["location"] == "/sign-in"
    assert stranger.post("/agent/cancel").status_code in (303, 401)
    asha = enter(site, ASHA)
    assert asha.post("/agent/cancel").status_code == 200  # only ever her own
    bela = enter(site, BELA)
    other = {"Sec-Fetch-Site": "cross-site"}
    assert bela.post("/agent/cancel", headers=other).status_code == 403
    code = {"code": code_of(site, "bela")}
    assert bela.post("/agent/key", data=code, headers=other).status_code == 403
    assert find_key(site.engine, key) is not None


def test_without_sign_in_there_is_no_page(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBOPS_SMTP_HOST", "")
    monkeypatch.setenv("JOBOPS_SMTP_USER", "")
    monkeypatch.setenv("JOBOPS_SMTP_PASSWORD", "")
    get_settings.cache_clear()
    assert site.browser().get("/agent").status_code == 404


def test_the_page_names_the_helper_of_this_user(site: Site) -> None:
    assert "make tailor-helper KEY=1" in enter(site, BELA).get("/agent").text
    assert "KEY=1" not in enter(site, ASHA).get("/agent").text
    assert helper_command(None) == "make tailor-helper"


# --- the helper -------------------------------------------------------------------------


def test_the_helper_works_for_the_user_of_its_key(site: Site) -> None:
    assert whose(site.engine, "").name == "owner"
    key = new_key(site.engine, "bela")
    assert whose(site.engine, key).name == "bela"
    cancel_key(site.engine, "bela")
    with pytest.raises(UnknownUser, match="cancelled"):  # never someone else instead
        whose(site.engine, key)
    key = new_key(site.engine, "bela")
    uninvite(site.engine, "bela")
    with pytest.raises(UnknownUser):
        whose(site.engine, key)
    invite(site.engine, "bela", BELA)


@pytest.mark.parametrize("source", ["typed", "file"])
def test_the_helper_hands_on_the_key_and_stops_when_it_is_cancelled(
    source: str,
    site: Site,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    key = new_key(site.engine, "bela")
    monkeypatch.setenv("JOBOPS_AGENT", "test-agent")
    monkeypatch.setenv("JOBOPS_TAILOR_COMMAND", f'["{sys.executable.replace(chr(92), "/")}"]')
    get_settings.cache_clear()
    sent: list[str] = []
    seen: list[Engine] = []

    def run(command: list[str], agent: str, task: Task, app_url: str, token: str) -> None:
        sent.append(token)

    def once(engine: Engine, agent: object, now: object) -> bool:
        seen.append(engine)
        agent(None)  # type: ignore[operator]
        cancel_key(site.engine, "bela")
        return True

    def typed(prompt: str) -> str:
        assert source == "typed"
        return f" {key}\n"

    file = tmp_path / "key"
    file.write_text(f"{key}\n", encoding="utf-8")
    monkeypatch.setattr(tailor_helper, "make_engine", lambda: site.engine)
    monkeypatch.setattr(tailor_helper, "configure_logging", lambda: None)
    monkeypatch.setattr(tailor_helper, "getpass", typed)
    monkeypatch.setattr(tailor_helper, "run_agent", run)
    monkeypatch.setattr(tailor_helper, "work_once", once)
    with pytest.raises(SystemExit, match="cancelled"):
        tailor_helper.main(["--key"] if source == "typed" else ["--key-file", str(file)])
    assert sent == [key]
    options = seen[0].get_execution_options()
    assert options["jobops_user_id"] == user(site.engine, "bela").id
    out = capsys.readouterr().out
    assert "Working for bela." in out and key not in out


def test_the_helper_does_not_start_without_a_good_key_file(
    site: Site, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """It must never work for ``JOBOPS_USER`` instead."""
    monkeypatch.setenv("JOBOPS_AGENT", "test-agent")
    monkeypatch.setenv("JOBOPS_TAILOR_COMMAND", f'["{sys.executable.replace(chr(92), "/")}"]')
    get_settings.cache_clear()
    monkeypatch.setattr(tailor_helper, "make_engine", lambda: site.engine)
    monkeypatch.setattr(tailor_helper, "configure_logging", lambda: None)
    file = tmp_path / "key"
    start = ["--key-file", str(file)]
    with pytest.raises(SystemExit, match="cannot be read"):
        tailor_helper.main(start)
    file.write_text(" \n", encoding="utf-8")
    with pytest.raises(SystemExit, match="is empty"):
        tailor_helper.main(start)
    assert "is empty" in caplog.text  # on a server nobody sees the window
    file.write_text("made-up", encoding="utf-8")
    with pytest.raises(SystemExit, match="wrong or was cancelled"):
        tailor_helper.main(start)
    key = new_key(site.engine, "bela")
    cancel_key(site.engine, "bela")
    file.write_text(key, encoding="utf-8")
    with pytest.raises(SystemExit, match="wrong or was cancelled") as stopped:
        tailor_helper.main(start)
    assert key not in str(stopped.value)
