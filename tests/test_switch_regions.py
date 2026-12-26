"""Switching a country on and off: replay, hide, purge (JOB-114)."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops.db.models import Company, Posting, PostingSource, RawFetch, Run
from jobops.decisions import decide
from jobops.llm import make_backend
from jobops.manual import JobForm, add_job
from jobops.postings.area import main, purge_region, region_counts
from jobops.postings.dedupe import store_postings
from jobops.postings.lifecycle import close_missing
from jobops.regions import region_label
from jobops.replay import replay_run
from jobops.scoring.agent import ScoreJob
from jobops.scoring.prescore import score_stale, top
from jobops.scoring.ranking import job_counts, skill_counts
from jobops.settings import get_settings
from test_region_filter import (
    AMERICAN,
    INDIAN,
    JOBS,
    NOW,
    key,
    move,
    posting,
    profile_id,
    shown,
)
from test_region_filter import client as client
from test_region_filter import db as db
from test_region_filter import switch as switch

type Switch = Callable[[str], None]
BOTH, INDIA, US = '["india", "us"]', '["india"]', '["us"]'


def titles(engine: Engine) -> set[str]:
    with Session(engine) as s:
        return {t.split()[0] for t in s.scalars(select(Posting.title))}


# --- off: hidden at once ----------------------------------------------------------------


def test_a_switched_off_country_is_hidden_and_comes_back(
    db: Engine,
    client: TestClient,
    switch: Switch,
) -> None:
    move(db, "Hyderabad", "United States")
    mine = profile_id(db)
    assert shown(client, region="us") == AMERICAN

    switch(INDIA)
    assert shown(client, region="us") == INDIAN
    assert shown(client) == INDIAN  # "Both" is also in India
    assert job_counts(db, mine, NOW).new == len(INDIAN)
    assert skill_counts(db, mine, ["Terraform"], NOW) == {"Terraform": len(INDIAN)}
    assert len(top(db, "example", now=NOW)) == len(INDIAN)
    keys = make_backend([ScoreJob(db, "example", clock=lambda: NOW)]).pending("score", 50)
    assert {int(k) for k in keys} == {key(db, title) for title in INDIAN}
    assert titles(db) == set(JOBS)  # nothing is deleted

    switch(BOTH)
    assert shown(client, region="us") == AMERICAN


def test_someone_whose_only_country_is_off_is_told(
    db: Engine,
    client: TestClient,
    switch: Switch,
) -> None:
    move(db, "United States")
    decide(db, profile_id(db), key(db, "Wide"), "applied", NOW)
    form = JobForm(title="Manual Site Reliability Engineer", company="Example Corp")
    note = "does not search for jobs in United States"
    assert note not in client.get("/").text

    switch(INDIA)
    assert shown(client) == set() and note in client.get("/").text
    assert shown(client, show="applied") == {"Wide"}
    add_job(db, form, NOW, 1)
    assert shown(client) == {"Manual"}


def test_runs_leave_the_hidden_jobs_alone(db: Engine, switch: Switch) -> None:
    """A switch must not close them: closed postings are deleted after 14 days."""

    def run(*found: str) -> None:
        with Session(db) as s:
            row = Run(trigger="manual")
            s.add(row)
            s.commit()
            run_id = row.id
        store_postings(db, [posting(title, *JOBS[title]) for title in found], run_id)
        close_missing(db, run_id, {"greenhouse": {"Example Corp"}})

    def still_open() -> set[str]:
        with Session(db) as s:
            rows = s.scalars(select(Posting.title).where(Posting.status != "closed"))
            return {t.split()[0] for t in rows}

    hidden = AMERICAN - INDIAN
    switch(INDIA)
    for _ in range(3):
        run("Indian")
    assert still_open() == {"Indian"} | hidden

    switch(BOTH)  # now it counts again that the board does not list them
    run("Indian", "American")
    run("Indian", "American")
    assert still_open() == {"Indian", "American"}


# --- purge ------------------------------------------------------------------------------


def test_a_purge_needs_the_country_to_be_off(db: Engine) -> None:
    with pytest.raises(ValueError, match="switched on"):
        purge_region(db, "us")
    with pytest.raises(ValueError, match="unknown region"):
        purge_region(db, "mars")
    assert titles(db) == set(JOBS)


def test_a_purge_keeps_what_someone_tracks(db: Engine, switch: Switch) -> None:
    decide(db, profile_id(db), key(db, "American"), "save", NOW)
    form = JobForm(
        title="Manual Site Reliability Engineer", company="Example Corp", location="Boston, MA"
    )
    add_job(db, form, NOW, 1)
    switch(INDIA)

    counted = purge_region(db, "us", dry_run=True)
    assert (counted.postings, counted.kept_tracked) == (2, 1)
    assert titles(db) == {*JOBS, "Manual"}

    done = purge_region(db, "us")
    assert (done.postings, done.kept_tracked) == (2, 1)
    # Not "Both", which is in India too, nor what is in no country JobOps knows
    assert titles(db) == {*JOBS, "Manual"} - {"World", "Wide"}
    assert purge_region(db, "us").postings == 0


def test_the_commands(
    db: Engine,
    db_url: str,
    switch: Switch,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DATABASE_URL", db_url)
    switch(INDIA)
    assert region_counts(db) == {"india": 2, "us": 4}
    main(["show"])
    out = capsys.readouterr().out
    assert "india: on, 2 open" in out and "us: off, 4 open" in out
    assert "make replay REGION=india" in out and "make purge REGION=us" in out
    for wrong in ("", "india"):  # an empty name must not mean everything
        with pytest.raises(SystemExit):
            main(["purge", "--region", wrong])
    assert titles(db) == set(JOBS)
    main(["purge", "--region", "us", "--dry-run"])
    assert "would delete 3 postings only in us" in capsys.readouterr().out
    main(["purge", "--region", "us"])
    assert "deleted 3 postings only in us" in capsys.readouterr().out


# --- on: replay -------------------------------------------------------------------------


@pytest.fixture
def fetched(db: Engine) -> Iterator[Engine]:
    """A run whose board listed jobs in both countries, and nothing stored from it."""
    jobs = [
        {
            "id": n,
            "title": f"{name} Site Reliability Engineer",
            "location": {"name": place},
            "absolute_url": f"https://boards.example.com/{n}",
            "updated_at": (NOW - timedelta(hours=5)).isoformat(),
            "content": "Terraform.",
        }
        for n, (name, place) in enumerate(
            (("Pune", "Pune, India"), ("Delta", "Bengaluru, India"), ("Texas", "United States")), 1
        )
    ]
    with Session(db) as s:
        s.execute(delete(Posting))
        company = Company(name="Replay Corp", ats="greenhouse", board_slug="replay")
        run = Run(trigger="manual")
        s.add_all([company, run])
        s.flush()
        s.add(
            RawFetch(
                run_id=run.id,
                company_id=company.id,
                source="greenhouse",
                url="https://boards-api.greenhouse.io/v1/boards/replay/jobs?content=true",
                status_code=200,
                body=json.dumps({"jobs": jobs, "meta": {"total": len(jobs)}}),
                body_sha256="0" * 64,
            )
        )
        s.commit()
        run_id, company_id = run.id, company.id
    yield db
    with Session(db) as s:
        for table in (Posting, RawFetch):
            s.execute(delete(table))
        s.execute(delete(Run).where(Run.id == run_id))
        s.execute(delete(Company).where(Company.id == company_id))
        s.commit()


def test_a_replay_shows_a_new_country_at_once(
    fetched: Engine,
    client: TestClient,
    switch: Switch,
) -> None:
    move(fetched, "Hyderabad", "United States")
    with pytest.raises(ValueError, match="us is switched off"):
        switch(INDIA)
        replay_run(fetched, region="us")

    switch(BOTH)
    assert replay_run(fetched, region="us", dry_run=True).stored is None
    report = replay_run(fetched, region="us")
    assert report.stored and report.stored.new == 1 and report.scored == 1
    assert titles(fetched) == {"Texas"}  # the Indian ones were not asked for
    html = client.get("/", params={"region": "us"}).text
    assert re.search(r"Texas Site Reliability", html)

    again = replay_run(fetched, region="us")
    assert again.stored and (again.stored.new, again.stored.changed) == (0, 0)
    replay_run(fetched)
    assert titles(fetched) == {"Texas", "Delta"}


def test_a_region_without_places_is_refused(
    db: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("JOBOPS_TARGET_LOCATIONS", '["Bengaluru, India"]')
    get_settings.cache_clear()
    with pytest.raises(ValueError, match="no place in United States"):
        replay_run(db, region="us")


# --- metrics ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("places", "label"),
    [
        (["Bengaluru, India", "Remote, India"], "india"),
        (["Austin, TX, United States"], "us"),
        (["Austin, TX, United States", "India"], "several"),
        (["Oslo"], "other"),
        ([], "other"),
    ],
)
def test_every_posting_counts_once(places: list[str], label: str) -> None:
    assert region_label(places) == label


def test_new_postings_are_counted_by_region(db: Engine) -> None:
    with Session(db) as s:
        s.execute(delete(PostingSource))
        s.execute(delete(Posting))
        s.commit()
    report = store_postings(db, [posting(title, *places) for title, places in JOBS.items()])
    assert {r: n for (_, r), n in report.new_by_region.items()} == {
        "india": 1, "us": 3, "several": 1, "other": 2,
    }  # fmt: skip
    assert sum(report.new_by_region.values()) == report.new
    score_stale(db, now=NOW)
