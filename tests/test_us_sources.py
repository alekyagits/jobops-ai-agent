"""Sources of a region are used only when it is on (JOB-111)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from typing import Any

import httpx2 as httpx
import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops.db.models import Company, Posting, Profile
from jobops.ingest import run_pipeline
from jobops.postings import from_source
from jobops.postings.location import region_of_place
from jobops.settings import get_settings
from jobops.sources import AdzunaAdapter, CompanyTarget, PoliteClient
from jobops.sources.adzuna import take_turns
from jobops.watchlist import WatchlistError, load, parse, sync, targets

pytestmark = pytest.mark.anyio

WATCHLIST = """
greenhouse:
  - {name: Everywhere, board_slug: everywhere}
  - {name: American, board_slug: american, regions: [us]}
  - {name: Indian, board_slug: indian, regions: [india]}
"""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def regions(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., None]]:
    def switch(names: str, **more: str) -> None:
        on = {"JOBOPS_REGIONS": names, "JOBOPS_TARGET_LOCATIONS": "", "ADZUNA_APP_ID": "test-id"}
        on |= {"ADZUNA_APP_KEY": "test-key-not-real", "JOBOPS_ADZUNA_ENABLED": "true"}
        for name, value in (on | more).items():
            monkeypatch.setenv(name, value)
        get_settings.cache_clear()

    yield switch
    get_settings.cache_clear()


@pytest.fixture
def clean(engine: Engine) -> Engine:
    with Session(engine) as s:
        for table in (Posting, Profile, Company):
            s.execute(delete(table))
        s.commit()
    return engine


def profile(engine: Engine, *cities: str) -> None:
    with Session(engine) as s:
        s.add(
            Profile(
                user_id=1,
                slug="p1",
                name="P",
                target_roles=["SRE", "Data Engineer"],
                experience_min=0,
                experience_max=3,
                locations=[{"city": c, "work_modes": ["remote"]} for c in cities],
                source_file="p1.yaml",
                content_sha256="0" * 64,
            )
        )
        s.commit()


def job(number: int, *area: str, shown: str = "Austin, Travis County") -> dict[str, Any]:
    return {
        "id": str(number),
        "title": "SRE",
        "company": {"display_name": "Example Corp"},
        "location": {"display_name": shown, "area": list(area)},
        "redirect_url": "https://www.adzuna.example/1",
        "created": "2026-12-24T09:00:00Z",
        "description": "Run Kubernetes.",
    }


# --- companies --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("on", "names"),
    [
        ('["india"]', ["Everywhere", "Indian"]),
        ('["us"]', ["American", "Everywhere"]),
        ('["india", "us"]', ["American", "Everywhere", "Indian"]),
    ],
)
def test_a_company_is_fetched_in_its_regions(
    clean: Engine, regions: Callable[..., None], on: str, names: list[str]
) -> None:
    regions(on)
    sync(clean, parse(WATCHLIST))
    assert [t.name for t in targets(clean, "greenhouse")] == names


def test_the_regions_of_a_company_can_change(clean: Engine) -> None:
    sync(clean, parse(WATCHLIST))
    report = sync(clean, parse(WATCHLIST.replace("regions: [us]", "regions: [india, us]")))
    assert report.updated == ["American"]
    with Session(clean) as s:
        found = s.scalars(select(Company.regions).where(Company.name == "American")).one()
    assert found == ["india", "us"]


def test_an_unknown_region_is_an_error() -> None:
    with pytest.raises(WatchlistError, match="mars"):
        parse("lever:\n  - {name: X, board_slug: x, regions: [mars]}\n")


def test_the_shipped_us_companies_are_only_for_the_us(
    clean: Engine, regions: Callable[..., None]
) -> None:
    entries = load()
    american = {e.name for e in entries if e.enabled and e.regions == ("us",)}
    assert len(american) >= 30
    sync(clean, entries)
    ats = ("greenhouse", "lever", "ashby", "workable", "keka", "eightfold", "oracle", "sitemap")
    regions('["india"]')
    without = {t.name for a in ats for t in targets(clean, a)}
    regions('["india", "us"]')
    assert {t.name for a in ats for t in targets(clean, a)} - without == american


# --- Adzuna -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("place", "region"),
    [
        ("India", "india"),
        ("Hyderabad", "india"),
        ("Bangalore", "india"),
        ("Somewhere", "india"),
        ("United States", "us"),
        ("Austin, TX", "us"),
        ("Seattle", "us"),
        ("Texas", "us"),
    ],
)
def test_a_place_of_a_profile_has_a_region(place: str, region: str) -> None:
    assert region_of_place(place) == region


def test_searches_follow_the_regions(clean: Engine, regions: Callable[..., None]) -> None:
    profile(clean, "Hyderabad", "India", "Austin, TX", "United States")

    def searched() -> list[tuple[str | None, str | None, str | None]]:
        return [(t.region, t.what, t.where) for t in AdzunaAdapter().targets(clean)]

    regions('["india"]')
    assert {region for region, _, _ in searched()} == {"india"}
    regions('["india", "us"]')
    both = searched()
    assert len(both) == 8
    assert ("us", "SRE", "Austin, TX") in both and ("us", "SRE remote", None) in both
    # A small budget is shared, although all the Indian places come first in the profile
    regions('["india", "us"]', JOBOPS_ADZUNA_DAILY_CALLS="4")
    assert [region for region, _, _ in searched()] == ["india", "us", "india", "us"]


def test_what_one_region_leaves_the_other_may_use() -> None:
    wanted = [CompanyTarget(str(n), "", region="india") for n in range(3)]
    wanted.append(CompanyTarget("a", "", region="us"))
    assert [t.name for t in take_turns(wanted)] == ["0", "a", "1", "2"]


@pytest.mark.parametrize(
    ("found", "label"),
    [
        (job(1, "US", "Texas", "Travis County", "Austin"), "Austin, TX, United States"),
        (job(1, "US", "Texas", "Travis County"), "Texas, United States"),
        (job(1, "US", "Texas"), "Texas, United States"),
        (job(1, "US", shown="US"), "United States"),
        (job(1, shown="Seattle"), "Seattle, WA, United States"),
        (job(1, shown=""), "United States"),
    ],
)
def test_a_us_place_is_understood(found: dict[str, Any], label: str) -> None:
    search = CompanyTarget("SRE in Austin", "", region="us")
    [posting] = AdzunaAdapter().parse(search, {"results": [found]})
    assert from_source(posting).locations == (label,)
    assert posting.external_id == "us-1"


# --- a whole run ------------------------------------------------------------------------


async def run(engine: Engine) -> list[str]:
    """The addresses that a run asks, without robots.txt."""
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        asked.append(request.url.path)
        if "adzuna" in request.url.host:
            american = "/us/" in request.url.path
            area = ("US",) if american else ("India", "Telangana", "Hyderabad")
            return httpx.Response(200, json={"results": [job(7, *area, shown="Hyderabad")]})
        return httpx.Response(200, json={"jobs": []})

    fast = {"adzuna": 1000.0, "greenhouse": 1000.0}
    client = PoliteClient(
        user_agent="jobops-test", rate_overrides=fast, transport=httpx.MockTransport(answer)
    )
    await run_pipeline(engine, ["adzuna", "greenhouse"], client=client)
    return asked


async def test_india_alone_calls_no_us_source(
    clean: Engine, regions: Callable[..., None], caplog: pytest.LogCaptureFixture
) -> None:
    sync(clean, parse(WATCHLIST))
    profile(clean, "Hyderabad", "United States")
    regions('["india"]')
    asked = await run(clean)
    assert asked and not any("/us/" in path or "american" in path for path in asked)

    regions('["india", "us"]')
    with caplog.at_level(logging.INFO, logger="jobops.ingest"):
        asked = await run(clean)
    assert any("/jobs/us/" in path for path in asked) and any("american" in p for p in asked)
    assert any("/jobs/in/" in path for path in asked) and any("indian" in p for p in asked)
    assert "(india, us)" in caplog.text
    with Session(clean) as s:  # the same number on two sites is two jobs
        places = {tuple(p.locations) for p in s.scalars(select(Posting))}
    assert places == {("Hyderabad, India",), ("United States",)}
