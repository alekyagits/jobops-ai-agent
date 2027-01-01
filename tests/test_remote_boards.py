"""Himalayas and We Work Remotely against saved samples (fake jobs, real field shape)."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops.db.models import Posting, PostingSource, Profile, Run
from jobops.ingest import run_pipeline
from jobops.postings import from_source
from jobops.settings import get_settings
from jobops.sources import (
    CompanyTarget,
    ContractError,
    HimalayasAdapter,
    PoliteClient,
    WeWorkRemotelyAdapter,
    collect_source,
)
from jobops.sources.remote_boards import board_searches, feed_items
from jobops.web.sources import source_text

pytestmark = pytest.mark.anyio

FIXTURES = Path(__file__).parent / "fixtures"
PAGE: dict[str, Any] = json.loads((FIXTURES / "himalayas/search.json").read_text("utf-8"))
FEED = (FIXTURES / "weworkremotely/feed.rss").read_text("utf-8")
SEARCH = CompanyTarget(name="DevOps in United States", board_slug="", what="DevOps", region="us")
STORED = CompanyTarget(name="stored jobs", board_slug="")
Answer = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def both_regions(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("JOBOPS_REGIONS", '["india", "us"]')
    monkeypatch.setenv("JOBOPS_TARGET_LOCATIONS", '["Remote, India", "Remote, United States"]')
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def client(answer: Answer, asked: list[httpx.URL] | None = None) -> PoliteClient:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if asked is not None:
            asked.append(request.url)
        return answer(request)

    return PoliteClient(
        transport=httpx.MockTransport(handle),
        rate_overrides={"himalayas": 10_000, "weworkremotely": 10_000},
        backoff=lambda _: 0,
    )


def test_on_by_default_and_one_setting_switches_both_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JOBOPS_REMOTE_BOARDS", raising=False)
    get_settings.cache_clear()
    assert HimalayasAdapter.enabled() and WeWorkRemotelyAdapter.enabled()
    monkeypatch.setenv("JOBOPS_REMOTE_BOARDS", "false")
    get_settings.cache_clear()
    assert not HimalayasAdapter.enabled() and not WeWorkRemotelyAdapter.enabled()


def test_the_pages_name_the_boards() -> None:
    assert source_text(["weworkremotely", "himalayas"]) == "Himalayas, We Work Remotely"


def test_himalayas_keeps_open_jobs_of_our_roles() -> None:
    devops, sre, platform = HimalayasAdapter().parse(SEARCH, PAGE)

    assert devops.external_id == "example-corp/jobs/devops-engineer"
    # The link as the board gives it, which its terms ask for
    assert devops.url == PAGE["jobs"][0]["applicationLink"]
    assert (devops.company, devops.title) == ("Example Corp", "DevOps Engineer")
    assert devops.posted_at is not None and devops.posted_at.year == 2026
    assert from_source(devops).locations == ("Remote, United States",)
    assert from_source(devops).work_mode == "remote"
    # The country Georgia is not read as the American state
    assert from_source(sre).locations == ("Remote, India", "Remote, United States")
    assert from_source(platform).locations == ("Remote, Anywhere",)


@pytest.mark.parametrize("data", [{}, [], {"jobs": None}, {"jobs": [{"title": "DevOps"}]}])
def test_himalayas_reports_another_shape(data: Any) -> None:
    with pytest.raises(ContractError):
        HimalayasAdapter().parse(SEARCH, data)


def test_searches_per_role_and_country_without_repeats(monkeypatch: pytest.MonkeyPatch) -> None:
    india = (["DevOps/SRE", "DBA"], [{"city": "Hyderabad"}, {"city": "India"}])
    usa = (["devops", "AI Engineer"], [{"city": "United States"}])
    both = [(s.what, s.region) for s in board_searches([india, usa, india])]
    assert both == [
        ("DevOps", "india"), ("SRE", "india"), ("DBA", "india"),
        ("devops", "us"), ("AI Engineer", "us"),
    ]  # fmt: skip
    monkeypatch.setenv("JOBOPS_REGIONS", '["india"]')
    get_settings.cache_clear()
    assert {s.region for s in board_searches([india, usa])} == {"india"}


async def test_himalayas_search_stops_at_a_short_page() -> None:
    full = {**PAGE, "jobs": [PAGE["jobs"][0]] * 20}
    asked: list[httpx.URL] = []

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=full if request.url.params["page"] == "1" else PAGE)

    async with client(answer, asked) as http:
        result = await collect_source(HimalayasAdapter(), http, [SEARCH])
    assert not result.errors
    assert [url.params["page"] for url in asked] == ["1", "2"]
    assert dict(asked[0].params) == {
        "q": "DevOps", "country": "US", "sort": "recent", "exclude_worldwide": "true",
        "ai_training": "hide", "page": "1",
    }  # fmt: skip


async def test_himalayas_looks_up_stored_jobs_it_did_not_find() -> None:
    adapter = HimalayasAdapter()
    still_open = {**PAGE["jobs"][0], "guid": "https://himalayas.app/companies/a/jobs/open"}
    expired = PAGE["jobs"][4]
    adapter.stored = [
        "a/jobs/open", "a/jobs/closed", "a/jobs/unknown", "a/jobs/expired",
        "example-corp/jobs/devops-engineer",
    ]  # fmt: skip
    asked: list[httpx.URL] = []

    def answer(request: httpx.Request) -> httpx.Response:
        match request.url.path.rpartition("/")[2]:
            case "search":
                return httpx.Response(200, json=PAGE)
            case "open":
                return httpx.Response(200, json={"job": still_open})
            case "expired":
                return httpx.Response(200, json={"job": expired})
            case "closed":
                return httpx.Response(410, json={})
            case _:
                return httpx.Response(404, json={})

    async with client(answer, asked) as http:
        result = await collect_source(adapter, http, [SEARCH, STORED])
    assert not result.errors
    assert "a/jobs/open" in {p.external_id for p in result.postings}
    assert result.gone == {"a/jobs/closed", "a/jobs/unknown", "a/jobs/expired"}
    assert not any(url.path.endswith("/devops-engineer") for url in asked), "the search had it"


async def test_a_refused_look_up_closes_nothing() -> None:
    adapter = HimalayasAdapter()
    adapter.stored = ["a/jobs/one", "a/jobs/two"]
    asked: list[httpx.URL] = []
    async with client(lambda _: httpx.Response(403), asked) as http:
        result = await collect_source(adapter, http, [STORED])
    assert len(asked) == 1 and not result.gone


async def test_himalayas_is_left_alone_after_too_many_requests() -> None:
    asked: list[httpx.URL] = []
    async with client(lambda _: httpx.Response(429), asked) as http:
        result = await collect_source(HimalayasAdapter(), http, [SEARCH, SEARCH, STORED])
        assert len(asked) == http.max_attempts
    assert len(result.errors) == 1 and not result.gone


def test_we_work_remotely_items() -> None:
    found = WeWorkRemotelyAdapter().parse(STORED, feed_items(FEED))
    devops, sre, cloud, poland = found

    assert devops.external_id == "example-corp-devops-engineer"
    assert (
        devops.url
        == "https://weworkremotely.com/remote-jobs/example-corp-devops-engineer?utm_source=rss"
    )
    assert (devops.company, devops.title) == ("Example Corp", "DevOps Engineer")
    assert devops.posted_at is not None and devops.posted_at.day == 30
    normal = from_source(devops)
    assert normal.locations == ("Remote, United States",)
    assert (normal.work_mode, normal.experience_min) == ("remote", 3.0)
    assert sre.title == "Site Reliability Engineer: Night Shift"
    assert from_source(sre).locations == ("Remote, Anywhere",)
    assert from_source(cloud).locations == ("Remote, India", "Remote, United States")
    assert from_source(poland).locations == ()


@pytest.mark.parametrize(
    "text",
    [
        "<html><body>Sign in</body></html>",
        "not xml",
        '<!DOCTYPE rss [<!ENTITY a "aaaa">]><rss><channel/></rss>',
    ],
)
def test_something_else_than_a_feed(text: str) -> None:
    with pytest.raises(ContractError):
        feed_items(text)


async def test_feeds_are_read_together() -> None:
    adapter = WeWorkRemotelyAdapter()
    adapter.stored = ["example-corp-devops-engineer", "example-corp-gone"]
    async with client(lambda _: httpx.Response(200, text=FEED)) as http:
        result = await collect_source(adapter, http, [STORED])
    assert result.fetched == 4, "a job in several feeds counts once"
    assert result.gone == {"example-corp-gone"}


async def test_a_missing_or_empty_feed_closes_nothing() -> None:
    def one_fails(request: httpx.Request) -> httpx.Response:
        bad = "full-stack" in request.url.path
        return httpx.Response(404 if bad else 200, text=FEED)

    empty = httpx.Response(200, text="<rss><channel></channel></rss>")
    for answer in (one_fails, lambda _: empty):  # pyright: ignore[reportUnknownVariableType, reportUnknownLambdaType]
        adapter = WeWorkRemotelyAdapter()
        adapter.stored = ["example-corp-gone"]
        async with client(answer) as http:  # pyright: ignore[reportUnknownArgumentType]
            result = await collect_source(adapter, http, [STORED])
        assert len(result.errors) == 1 and not result.gone


async def test_runs_store_jobs_and_close_the_gone_ones(engine: Engine) -> None:
    with Session(engine) as s:
        for table in (Posting, Run, Profile):
            s.execute(delete(table))
        s.commit()

    def status() -> dict[str, str]:
        with Session(engine) as s:
            rows = s.execute(
                select(PostingSource.external_id, Posting.status).join(
                    Posting, Posting.id == PostingSource.posting_id
                )
            )
            return {id_: state for id_, state in rows}

    feeds = [FEED] + [FEED.replace("example-corp-devops-engineer", "example-corp-other")] * 2
    for feed in feeds:
        http = client(lambda _, text=feed: httpx.Response(200, text=text))
        _, report = await run_pipeline(engine, ["weworkremotely"], client=http)
        assert report.status == "succeeded"
    # The same job under a new address keeps its posting; the worldwide one is outside the area
    assert set(status()) == {
        "example-corp-devops-engineer", "example-corp-other", "example-corp-cloud",
    }  # fmt: skip
    assert "closed" not in status().values()

    without = FEED.replace("example-corp-cloud", "example-corp-none").replace(
        "Example Corp: Cloud Engineer", "Example Corp: Content Editor"
    )
    for expected in ("new", "closed"):  # two runs in a row
        http = client(lambda _: httpx.Response(200, text=without))
        await run_pipeline(engine, ["weworkremotely"], client=http)
        assert status()["example-corp-cloud"] == expected
