"""The job drawer beside the list, and the notes written in it (JOB-76)."""

from __future__ import annotations

import html as html_lib
import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.orm import Session

from jobops.db.models import Application, EvalLabel, JobNote, Posting, Profile
from jobops.notes import MAX_LENGTH, find_note, save_note
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.retention import purge
from jobops.scoring.prescore import score_stale
from jobops.web.jobs import jobs_router

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
HTMX = {"HX-Request": "true"}


@pytest.fixture
def db(engine: Engine) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            for table in (JobNote, Application, EvalLabel, Posting, Profile):
                s.execute(delete(table))
            s.commit()

    wipe()
    sync_profiles(engine, [EXAMPLE])
    store_postings(
        engine,
        [
            NormalizedPosting(
                source="greenhouse",
                external_id="1",
                company="Example Corp",
                title="Site Reliability Engineer",
                locations=("Hyderabad, India",),
                work_mode="hybrid",
                experience_min=2,
                experience_max=4,
                apply_url="https://boards.example.com/1",
                description_text="Run <b>Kubernetes</b>.\nWrite Python.",
                posted_at=NOW - timedelta(days=1),
            )
        ],
    )
    score_stale(engine, now=NOW)
    yield engine
    wipe()


@pytest.fixture
def client(db: Engine) -> TestClient:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    return TestClient(
        app,
        base_url="http://127.0.0.1",
        headers={"Sec-Fetch-Site": "same-origin"},
        follow_redirects=False,
    )


@pytest.fixture
def ids(db: Engine) -> tuple[int, int]:
    with Session(db) as s:
        return s.scalars(select(Profile.id)).one(), s.scalars(select(Posting.id)).one()


def test_the_drawer_shows_the_job(client: TestClient, ids: tuple[int, int]) -> None:
    resp = client.get(f"/jobs/{ids[1]}/drawer?profile=example&city=Hyderabad", headers=HTMX)
    assert resp.status_code == 200
    html = resp.text
    assert "<html" not in html
    assert "Example Corp · Hyderabad, India · Hybrid · 2-4 yrs" in html
    assert len(re.findall(r"<span>[\d.]+ of \d+</span>", html)) == 5
    assert "Run &lt;b&gt;Kubernetes&lt;/b&gt;" in html
    assert 'href="https://boards.example.com/1"' in html
    assert re.findall(r'<button formaction[^>]*aria-label="([^":]+)', html) == [
        "Save", "Mark applied", "Tailor resume"
    ]  # fmt: skip
    assert f"/jobs/{ids[1]}/save?profile=example&amp;city=Hyderabad&amp;view=drawer" in html


def test_without_a_description_it_links_to_the_posting(
    db: Engine, client: TestClient, ids: tuple[int, int]
) -> None:
    with Session(db) as s:
        s.execute(update(Posting).values(description_text=None))
        s.commit()
    assert "Read it in the original posting" in client.get(f"/jobs/{ids[1]}/drawer").text


def test_the_list_opens_the_drawer_from_its_address(
    client: TestClient, ids: tuple[int, int]
) -> None:
    assert 'data-drawer="/jobs/' in client.get("/").text
    opened = client.get(f"/?job={ids[1]}").text
    assert 'aria-labelledby="drawer-title" open>' in opened
    assert 'id="drawer-title"' in opened
    for job in ("999", "abc", ""):
        resp = client.get(f"/?job={job}")
        assert resp.status_code == 200
        assert 'id="drawer-title"' not in resp.text
    # filtering swaps the list alone, and its address has no job
    part = client.get(f"/?job={ids[1]}", headers=HTMX)
    assert 'id="drawer-title"' not in part.text
    assert part.headers["HX-Push-Url"] == "/?profile=example"


def test_a_button_in_the_drawer_updates_the_list_too(
    client: TestClient, ids: tuple[int, int]
) -> None:
    html = client.post(f"/jobs/{ids[1]}/save?view=drawer", headers=HTMX).text
    assert html.strip().startswith('<div id="drawer-actions"')
    assert f'<li id="job-{ids[1]}" hx-swap-oob="true">' in html
    assert "<span>Saved</span> <b>1</b>" in html
    assert "Saved today" in html and "<strong>Saved</strong> today" in html
    assert "#toast" not in html  # the drawer covers it
    back = client.post(f"/jobs/{ids[1]}/undo?profile=example&view=drawer")  # no JavaScript
    assert (back.status_code, back.headers["location"]) == (303, f"/?profile=example&job={ids[1]}")


def test_a_note_is_saved_changed_and_removed(
    db: Engine, client: TestClient, ids: tuple[int, int]
) -> None:
    url = f"/jobs/{ids[1]}/note?profile=example"
    text = "\nAsk about <on-call>\r\nसैलरी & team"
    resp = client.post(url, data={"text": text}, headers=HTMX)
    assert (resp.status_code, resp.text) == (200, "Saved")
    shown = client.get(f"/?job={ids[1]}").text
    area = re.search(r"<textarea[^>]*>\n(.*?)</textarea>", shown, re.S)
    assert area and html_lib.unescape(area[1]) == text.replace("\r\n", "\n")
    client.post(f"/jobs/{ids[1]}/skip", headers=HTMX)
    client.post(f"/jobs/{ids[1]}/undo", headers=HTMX)
    assert find_note(db, *ids).startswith("\nAsk")  # the buttons leave it alone
    client.post(url, data={"text": "Shorter"}, headers=HTMX)
    assert find_note(db, *ids) == "Shorter"
    client.post(url, data={"text": "  \n"}, headers=HTMX)
    with Session(db) as s:
        assert s.scalars(select(JobNote)).all() == []
    back = client.post(url, data={"text": "Plain form"})
    assert (back.status_code, back.headers["location"]) == (303, f"/?profile=example&job={ids[1]}")


def test_notes_that_are_refused(db: Engine, client: TestClient, ids: tuple[int, int]) -> None:
    url = f"/jobs/{ids[1]}/note"
    assert client.post(url, data={"text": "x" * (MAX_LENGTH + 1)}).status_code == 422
    other = {"Sec-Fetch-Site": "cross-site"}
    assert client.post(url, data={"text": "x"}, headers=other).status_code == 403
    assert client.post("/jobs/999/note", data={"text": "x"}).status_code == 404
    assert client.post(f"{url}?profile=nobody", data={"text": "x"}).status_code == 404
    assert client.get("/jobs/999/drawer").status_code == 404
    assert find_note(db, *ids) == ""


def test_a_job_with_a_note_is_never_deleted(db: Engine, ids: tuple[int, int]) -> None:
    save_note(db, *ids, "Call back in March", NOW)
    with Session(db) as s:
        s.execute(update(Posting).values(status="closed", closed_at=NOW - timedelta(days=30)))
        s.commit()
    report = purge(db, days=14, now=NOW)
    assert (report.postings, report.kept_tracked) == (0, 1)
    save_note(db, *ids, "", NOW)
    assert purge(db, days=14, now=NOW).postings == 1
