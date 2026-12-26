"""The Region filter and the countries a person sees (JOB-110)."""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.orm import Session

from jobops.db.models import Posting, Prescore, Profile
from jobops.decisions import decide
from jobops.llm import make_backend
from jobops.manual import JobForm, add_job
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.regions import regions_of
from jobops.scoring.agent import ScoreJob
from jobops.scoring.prescore import score_stale, top
from jobops.scoring.ranking import job_counts, skill_counts
from jobops.settings import get_settings
from jobops.web.jobs import jobs_router

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
JOBS = {
    "Indian": ("Hyderabad, India",),
    "Both": ("Austin, TX, United States", "Bengaluru, India"),
    "World": ("Remote, Anywhere", "Remote, United States"),
    "Unknown": ("Oslo",),
    "Nowhere": (),
    "American": ("Austin, TX, United States",),
    "Wide": ("United States",),
}
INDIAN = {"Indian", "Both"}
AMERICAN = {"Both", "World", "American", "Wide"}


def posting(title: str, *places: str) -> NormalizedPosting:
    return NormalizedPosting(
        source="greenhouse",
        external_id=title,
        company="Example Corp",
        title=f"{title} Site Reliability Engineer",
        locations=places,
        work_mode="hybrid",
        skills=("Terraform",),
        description_text="Terraform.",
        apply_url="https://boards.example.com/1",
        posted_at=NOW - timedelta(hours=5),
    )


@pytest.fixture
def switch(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], None]]:
    def on(names: str) -> None:
        monkeypatch.setenv("JOBOPS_REGIONS", names)
        get_settings.cache_clear()

    yield on
    get_settings.cache_clear()


@pytest.fixture
def db(engine: Engine, switch: Callable[[str], None]) -> Iterator[Engine]:
    """Jobs in many places, and the example profile, which wants India."""

    def wipe() -> None:
        with Session(engine) as s:
            for table in (Profile, Posting):  # its applications go with a profile
                s.execute(delete(table))
            s.commit()

    wipe()
    switch('["india", "us"]')
    sync_profiles(engine, [EXAMPLE])
    store_postings(engine, [posting(title, *places) for title, places in JOBS.items()])
    score_stale(engine, now=NOW)
    yield engine
    wipe()


def move(engine: Engine, *cities: str) -> None:
    """Let the person look for work in these places."""
    places = [{"city": city, "work_modes": ["remote", "hybrid", "onsite"]} for city in cities]
    with Session(engine) as s:
        s.execute(update(Profile).values(locations=places))
        s.commit()


@pytest.fixture
def client(db: Engine) -> TestClient:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    return TestClient(app, base_url="http://127.0.0.1")


def shown(client: TestClient, **params: str) -> set[str]:
    html = client.get("/", params=params).text
    return set(re.findall(r"<h2>(?:<a [^>]*>)?(\w+) Site Reliability", html))


def key(engine: Engine, title: str) -> int:
    with Session(engine) as s:
        return s.scalars(select(Posting.id).where(Posting.title.startswith(title))).one()


def profile_id(engine: Engine) -> int:
    with Session(engine) as s:
        return s.scalars(select(Profile.id)).one()


def test_the_list_has_only_the_countries_of_the_profile(db: Engine, client: TestClient) -> None:
    assert shown(client) == INDIAN
    assert "<b>2</b> open jobs" in client.get("/").text
    move(db, "United States")
    assert shown(client) == AMERICAN
    move(db, "Austin, TX")
    assert shown(client) == AMERICAN
    move(db, "Hyderabad", "Austin, TX")
    assert shown(client) == INDIAN | AMERICAN


@pytest.mark.parametrize("mode", ["remote", "hybrid", "onsite"])
def test_every_way_to_work_must_be_in_the_country(
    db: Engine, client: TestClient, mode: str
) -> None:
    with Session(db) as s:
        s.execute(update(Posting).values(work_mode=mode))
        s.commit()
    move(db, "United States")
    assert shown(client, mode=mode) == AMERICAN


@pytest.mark.parametrize("region", ["india", "all", "mars"])
def test_the_address_cannot_ask_for_another_country(
    db: Engine, client: TestClient, region: str
) -> None:
    move(db, "United States")
    assert shown(client, region=region) == AMERICAN


def test_the_numbers_agree_with_the_list(db: Engine) -> None:
    mine = profile_id(db)
    assert job_counts(db, mine, NOW).new == len(INDIAN)
    assert skill_counts(db, mine, ["Terraform"], NOW) == {"Terraform": len(INDIAN)}
    assert len(top(db, "example", now=NOW)) == len(INDIAN)


def test_the_agent_scores_only_the_persons_countries(db: Engine) -> None:
    keys = make_backend([ScoreJob(db, "example", clock=lambda: NOW)]).pending("score", 50)
    assert {int(k) for k in keys} == {key(db, title) for title in INDIAN}


def test_what_a_person_decided_is_shown_wherever_it_is(db: Engine, client: TestClient) -> None:
    mine = profile_id(db)
    decide(db, mine, key(db, "American"), "save", NOW)
    decide(db, mine, key(db, "Wide"), "applied", NOW)
    decide(db, mine, key(db, "Indian"), "save", NOW)
    assert shown(client, show="saved") == {"American", "Indian"}
    assert shown(client, show="applied") == {"Wide"}
    counts = job_counts(db, mine, NOW)
    assert (counts.saved, counts.applied) == (2, 1)


def test_a_job_added_by_hand_stays(db: Engine, client: TestClient) -> None:
    form = JobForm(
        title="Manual Site Reliability Engineer",
        company="Example Corp",
        location="Boston, MA",
        posted="2026-12-25",
        description="Terraform.",
    )
    add_job(db, form, NOW, 1)
    assert shown(client) == INDIAN | {"Manual"}


def test_the_filter_works_with_the_others(db: Engine, client: TestClient) -> None:
    move(db, "Hyderabad", "Bengaluru", "United States")
    with Session(db) as s:
        best = Prescore.posting_id == key(db, "American")
        s.execute(update(Prescore).values(total=10))
        s.execute(update(Prescore).where(best).values(total=90))
        s.commit()
    assert shown(client, region="us") == AMERICAN
    assert shown(client, region="us", score="80") == {"American"}
    assert shown(client, region="india", score="80") == set()
    assert shown(client, region="us", skills="Terraform", mode="hybrid") == AMERICAN
    assert shown(client, region="us", skills="Kafka") == set()
    assert shown(client, region="us", city="Bengaluru") == {"Both"}
    assert shown(client, region="us", sort="company", role="DevOps/SRE") == AMERICAN
    html = client.get("/", params={"region": "us", "score": "80"}).text
    assert "region=us" in html.split('class="job"')[1]  # a job's links remember the filter


def test_the_filter_and_the_tags(db: Engine, client: TestClient) -> None:
    html = client.get("/").text
    assert 'name="region"' not in html  # one country: nothing to choose
    both = next(part for part in html.split("<article")[1:] if "Both Site" in part)
    assert re.findall(r'<li class="region">([^<]+)', both) == ["India", "United States"]

    move(db, "Hyderabad", "United States")
    html = client.get("/", params={"region": "us"}).text
    options = re.search(r'<select name="region">(.*?)</select>', html, re.S)
    assert options and 'value="us" selected' in options[1]
    names = re.findall(r">([^<>]+)</option>", options[1])
    assert names == ["All my countries", "India", "United States"]


def test_the_drawer_and_the_page_of_a_job_have_the_tag(db: Engine, client: TestClient) -> None:
    number = key(db, "American")
    for path in (f"/jobs/{number}/drawer", f"/jobs/{number}"):
        assert '<li class="region">United States</li>' in client.get(path).text


def test_one_country_has_no_filter_and_no_tags(
    client: TestClient, switch: Callable[[str], None]
) -> None:
    switch('["india"]')
    html = client.get("/", params={"region": "us"}).text
    assert 'name="region"' not in html and 'class="region"' not in html
    assert shown(client, region="us") == INDIAN  # jobs from when the US was on stay hidden


def test_regions_of_a_posting() -> None:
    assert [r.name for r in regions_of(["Austin, TX, United States", "India"])] == ["india", "us"]
    assert regions_of(["Remote, Anywhere", "Oslo", "New India Street"]) == ()
