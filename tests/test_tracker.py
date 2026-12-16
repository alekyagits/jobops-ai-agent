"""The application tracker (JOB-49): allowed moves, and a dated event for every change."""

from __future__ import annotations

import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args

import pytest
from alembic import command
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, delete, func, select, text, update
from sqlalchemy.orm import Session

from jobops.db import alembic_config
from jobops.db.models import (
    APPLICATION_STATES,
    Application,
    ApplicationEvent,
    EvalLabel,
    Posting,
    Profile,
)
from jobops.decisions import decide
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.retention import purge
from jobops.tracker import FIRST, MOVES, Change, Stage, furthest, move, tracked_jobs
from jobops.web.jobs import jobs_router

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
DAY = timedelta(days=1)
HTMX = {"HX-Request": "true"}
OWN = {"Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def db(engine: Engine) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            for table in (Application, EvalLabel, Posting, Profile):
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
                apply_url="https://boards.example.com/1",
            )
        ],
    )
    yield engine
    wipe()


def ids(engine: Engine) -> tuple[int, int]:
    with Session(engine) as s:
        return s.scalars(select(Profile.id)).one(), s.scalars(select(Posting.id)).one()


def current(engine: Engine) -> tuple[str, datetime]:
    with Session(engine) as s:
        app = s.scalars(select(Application)).one()
        return app.state, app.changed_at


def put(engine: Engine, stage: Stage) -> None:
    """Start at a stage, without a history."""
    profile, posting = ids(engine)
    with Session(engine) as s:
        s.add(Application(profile_id=profile, posting_id=posting, state=stage))
        s.commit()


def history(engine: Engine, profile_id: int, posting_id: int) -> list[Change]:
    jobs = tracked_jobs(engine, profile_id)
    return [c for job in jobs if job.posting_id == posting_id for c in job.changes]


def events(engine: Engine) -> int:
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(ApplicationEvent)) or 0


def test_every_stage_is_covered() -> None:
    assert set(MOVES) == set(APPLICATION_STATES) == set(get_args(Stage.__value__))


def test_every_change_is_recorded(db: Engine) -> None:
    path: list[Stage] = ["saved", "applied", "interviewing", "offer"]
    for day, stage in enumerate(path):
        assert move(db, *ids(db), stage, NOW + day * DAY)
    assert current(db) == ("offer", NOW + 3 * DAY)
    assert history(db, *ids(db)) == [
        Change(None, "saved", NOW),
        Change("saved", "applied", NOW + DAY),
        Change("applied", "interviewing", NOW + 2 * DAY),
        Change("interviewing", "offer", NOW + 3 * DAY),
    ]


@pytest.mark.parametrize("before", APPLICATION_STATES)
@pytest.mark.parametrize("after", APPLICATION_STATES)
def test_only_the_listed_moves_are_allowed(db: Engine, before: Stage, after: Stage) -> None:
    put(db, before)
    allowed = after in MOVES[before]
    assert move(db, *ids(db), after, NOW) is allowed
    assert current(db)[0] == (after if allowed else before)
    assert history(db, *ids(db)) == ([Change(before, after, NOW)] if allowed else [])


@pytest.mark.parametrize("stage", APPLICATION_STATES)
def test_entering_the_tracker(db: Engine, stage: Stage) -> None:
    assert move(db, *ids(db), stage, NOW) is (stage in FIRST)
    assert events(db) == (1 if stage in FIRST else 0)


def test_the_buttons_write_history_too(db: Engine) -> None:
    decide(db, *ids(db), "save", NOW)
    decide(db, *ids(db), "save", NOW + DAY)  # no change, so no event
    decide(db, *ids(db), "applied", NOW + 2 * DAY)
    decide(db, *ids(db), "save", NOW + 3 * DAY)
    assert [(c.before, c.after) for c in history(db, *ids(db))] == [
        (None, "saved"),
        ("saved", "applied"),
        ("applied", "saved"),
    ]


def test_dropping_a_saved_job_removes_its_history(db: Engine) -> None:
    decide(db, *ids(db), "save", NOW)
    decide(db, *ids(db), "undo", NOW)
    assert history(db, *ids(db)) == []
    assert events(db) == 0


def test_two_changes_at_once_leave_one_event(db: Engine) -> None:
    where = ids(db)
    stages: tuple[Stage, ...] = ("applied", "interviewing")
    for stage in stages:
        with ThreadPoolExecutor(4) as pool:
            clicks = [pool.submit(move, db, *where, stage, NOW) for _ in range(4)]
        assert [click.result() for click in clicks].count(True) == 1
    assert events(db) == 2


@pytest.mark.parametrize("stage", APPLICATION_STATES)
def test_tracked_postings_are_kept_at_every_stage(db: Engine, stage: Stage) -> None:
    put(db, stage)
    with Session(db) as s:
        s.execute(update(Posting).values(status="closed", closed_at=NOW - 60 * DAY))
        s.commit()
    report = purge(db, days=14, now=NOW)
    assert (report.postings, report.kept_tracked) == (0, 1)


def test_the_migration_starts_a_history_for_tracked_jobs(db: Engine, db_url: str) -> None:
    put(db, "applied")
    changed = current(db)[1]
    config = alembic_config(db_url)
    command.downgrade(config, "0010")
    command.upgrade(config, "head")
    other = create_engine(db_url)
    with other.connect() as conn:
        rows = conn.execute(text("SELECT from_state, to_state, at FROM application_event")).all()
    other.dispose()
    assert [tuple(r) for r in rows] == [(None, "applied", changed)]


@pytest.mark.parametrize(
    ("path", "reached"),
    [
        (["saved"], (0, 0, 0)),
        (["applied"], (1, 0, 0)),
        (["applied", "rejected"], (1, 0, 0)),
        (["applied", "interviewing", "rejected"], (1, 1, 0)),
        (["applied", "offer", "withdrawn"], (1, 1, 1)),
        (["applied", "interviewing", "applied"], (1, 0, 0)),  # the interview was a slip
        (["applied", "saved"], (0, 0, 0)),
    ],
)
def test_how_far_a_job_got(db: Engine, path: list[Stage], reached: tuple[int, int, int]) -> None:
    for stage in path:
        assert move(db, *ids(db), stage, NOW)
    jobs = tracked_jobs(db, ids(db)[0])
    assert tuple(furthest(jobs, s) for s in ("applied", "interviewing", "offer")) == reached


# --- the page ---------------------------------------------------------------------------


@pytest.fixture
def client(db: Engine) -> TestClient:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    return TestClient(app, base_url="http://127.0.0.1", headers=OWN, follow_redirects=False)


def counts(html: str) -> dict[str, int]:
    found = re.findall(r"<strong>(\d+)</strong> (\w+)", html)
    return {stage: int(number) for number, stage in found}


def buttons(html: str) -> list[str]:
    return re.findall(r"<button [^>]*>([^<]+)</button>", html)


def test_an_empty_tracker(client: TestClient) -> None:
    html = client.get("/tracker").text
    assert "No jobs here yet" in html
    assert set(counts(html).values()) == {0}
    assert len(counts(html)) == 6


def test_jobs_are_listed_by_stage_with_history(db: Engine, client: TestClient) -> None:
    move(db, *ids(db), "saved", NOW)
    move(db, *ids(db), "applied", datetime(2026, 12, 17, 20, 0, tzinfo=UTC))  # 01:30 in India
    html = client.get("/tracker").text
    assert counts(html)["Applied"] == 1
    assert 'id="applied"' in html
    assert 'id="saved"' not in html
    assert "Applied on 18 Dec 2026" in html
    assert re.findall(r"</time> (\w+)", html) == ["Saved", "Applied"]
    assert "applied to 1 job:" in html
    assert buttons(html) == ["Interviewing", "Offer", "Rejected", "Withdrawn", "Back to saved"]


def test_a_button_moves_the_job_and_the_counts(db: Engine, client: TestClient) -> None:
    posting = ids(db)[1]
    move(db, *ids(db), "applied", NOW)
    resp = client.post(f"/tracker/{posting}/interviewing", headers=HTMX)
    assert resp.status_code == 200
    assert "<html" not in resp.text
    assert "Moved to interviewing: Site Reliability Engineer, Example Corp." in resp.text
    assert (counts(resp.text)["Applied"], counts(resp.text)["Interviewing"]) == (0, 1)
    assert current(db) == ("interviewing", NOW)


def test_a_move_that_no_longer_fits_changes_nothing(db: Engine, client: TestClient) -> None:
    move(db, *ids(db), "saved", NOW)
    resp = client.post(f"/tracker/{ids(db)[1]}/offer", headers=HTMX)
    assert "Nothing was moved" in resp.text
    assert current(db)[0] == "saved"


def test_without_javascript_the_tracker_loads_again(db: Engine, client: TestClient) -> None:
    move(db, *ids(db), "saved", NOW)
    resp = client.post(f"/tracker/{ids(db)[1]}/applied?profile=example")
    assert (resp.status_code, resp.headers["location"]) == (303, "/tracker?profile=example")
    assert current(db)[0] == "applied"


def test_refused_requests(db: Engine, client: TestClient) -> None:
    posting = ids(db)[1]
    assert client.post(f"/tracker/{posting}/saved").status_code == 404  # not tracked
    assert events(db) == 0
    move(db, *ids(db), "saved", NOW)
    for path in (f"{posting}/hired", "abc/applied", "999/applied", f"{posting}/applied?profile=x"):
        assert client.post(f"/tracker/{path}").status_code == 404
    other = {"Sec-Fetch-Site": "cross-site"}
    assert client.post(f"/tracker/{posting}/applied", headers=other).status_code == 403
    assert client.get("/tracker", headers={"Host": "evil.example.com"}).status_code == 421
    assert client.get("/tracker?profile=nobody").status_code == 404
    assert current(db)[0] == "saved"


def test_titles_are_escaped(db: Engine, client: TestClient) -> None:
    move(db, *ids(db), "saved", NOW)
    with Session(db) as s:
        s.execute(update(Posting).values(title="<script>x</script>", status="closed"))
        s.commit()
    html = client.get("/tracker").text
    assert "<script>x" not in html
    assert "no longer lists this job" in html
