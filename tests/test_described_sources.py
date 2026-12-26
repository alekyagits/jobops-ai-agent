"""Eightfold and Oracle Recruiting against made-up samples in the real shape (JOB-133)."""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops.db.models import Company, Posting, Run
from jobops.ingest import run_pipeline
from jobops.postings import from_source
from jobops.settings import get_settings
from jobops.sources import (
    CompanyTarget,
    ContractError,
    EightfoldAdapter,
    FetchError,
    OracleAdapter,
    PoliteClient,
)
from jobops.sources.described import DescribedAdapter
from jobops.watchlist import WatchlistError, load, parse, sync

pytestmark = pytest.mark.anyio

FIXTURES = Path(__file__).parent / "fixtures"
SLUGS = {"eightfold": "jobs.example.com/example.com", "oracle": "example.fa.example.com/CX_1"}
ADAPTERS: dict[str, type[DescribedAdapter]] = {
    "eightfold": EightfoldAdapter,
    "oracle": OracleAdapter,
}
TEXT = "<p>Run Kubernetes with Terraform. 2+ years of experience.</p>"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def in_the_us(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("JOBOPS_REGIONS", '["us"]')
    places = ["United States", "Remote, United States", "New York, NY, United States"]
    monkeypatch.setenv("JOBOPS_TARGET_LOCATIONS", json.dumps(places))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def sample(ats: str) -> dict[str, Any]:
    return json.loads((FIXTURES / ats / "jobs.json").read_text(encoding="utf-8"))


def company(ats: str) -> CompanyTarget:
    return CompanyTarget(name="Example Corp", board_slug=SLUGS[ats])


class Site:
    """A careers site that counts what is asked for."""

    def __init__(self, ats: str) -> None:
        self.ats, self.lists, self.details = ats, 0, list[str]()
        self.detail_status = 200
        self.pages: Callable[[int], Any] = lambda start: sample(ats)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, request.url.params
        if path == "/robots.txt":
            return httpx.Response(404)
        finder = params.get("finder", "")
        detail = path.rpartition("/jobs/")[2] if "/jobs/" in path else ""
        if finder.startswith("ById"):
            detail = finder.split('"')[1]
        if detail:
            self.details.append(detail)
            body: Any = {"job_description": TEXT}
            if self.ats == "oracle":
                body = {"items": [{"ExternalDescriptionStr": TEXT}]}
            return httpx.Response(self.detail_status, json=body)
        self.lists += 1
        start = params.get("start") or finder.partition("offset=")[2].partition(",")[0]
        return httpx.Response(200, json=self.pages(int(start)))

    def client(self) -> PoliteClient:
        client = PoliteClient(
            user_agent="jobops-test",
            max_attempts=1,
            rate_overrides={self.ats: 1000},
            transport=httpx.MockTransport(self),
        )
        client.configure_source(self.ats, 1)
        return client


def test_eightfold_fields() -> None:
    first, second, third = EightfoldAdapter().parse(company("eightfold"), sample("eightfold"))
    assert (first.external_id, first.title) == ("700000000001", "Site Reliability Engineer")
    assert first.url == "https://jobs.example.com/careers/job/700000000001"
    assert first.locations == (
        "Los Gatos, California, United States",
        "New York, New York, United States",
    )
    assert first.posted_at == datetime(2026, 12, 22, tzinfo=UTC)
    assert (first.departments, first.workplace_type) == (("Engineering",), "onsite")
    assert (second.departments, second.workplace_type) == ((), None)  # "on-site", but remote
    assert from_source(first).locations == (
        "Los Gatos, CA, United States",
        "New York, NY, United States",
    )
    remote = from_source(second)
    assert (remote.locations, remote.work_mode) == (("Remote, United States",), "remote")
    assert third.workplace_type == "remote"


def test_oracle_fields() -> None:
    first, second, third = OracleAdapter().parse(company("oracle"), sample("oracle"))
    assert (first.external_id, first.workplace_type) == ("example-4601", "remote")
    assert first.url == (
        "https://example.fa.example.com/hcmUI/CandidateExperience/en/sites/CX_1/job/4601"
    )
    assert first.posted_at == datetime(2026, 12, 23, tzinfo=UTC)
    assert second.locations == ("Poland", "United States")
    assert third.workplace_type is None
    remote = from_source(first)
    assert (remote.locations, remote.work_mode) == (("Remote, United States",), "remote")


@pytest.mark.parametrize("ats", ["eightfold", "oracle"])
async def test_a_description_is_read_once_and_only_in_the_area(ats: str) -> None:
    site, adapter = Site(ats), ADAPTERS[ats]()
    async with site.client() as client:
        first, second, third = await adapter.fetch(client, company(ats))
        assert (first.description_html, second.description_html) == (TEXT, TEXT)
        assert third.description_html is None  # not in the US
        assert len(site.details) == 2
        adapter.stored = {first.external_id: "<p>Stored</p>"}
        again = await adapter.fetch(client, company(ats))
    assert [p.description_html for p in again] == ["<p>Stored</p>", TEXT, None]
    assert len(site.details) == 3


@pytest.mark.parametrize("ats", ["eightfold", "oracle"])
async def test_the_newest_come_first_and_a_run_has_a_limit(
    ats: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ADAPTERS[ats], "descriptions_per_run", 1)
    site = Site(ats)
    async with site.client() as client:
        found = await ADAPTERS[ats]().fetch(client, company(ats))
    assert [bool(p.description_html) for p in found] == [True, False, False]


@pytest.mark.parametrize(("status", "asked"), [(404, 2), (403, 1), (503, 1)])
@pytest.mark.parametrize("ats", ["eightfold", "oracle"])
async def test_a_description_that_fails_loses_no_job(ats: str, status: int, asked: int) -> None:
    """A closed job is passed over; when the site refuses, we stop asking."""
    site = Site(ats)
    site.detail_status = status
    async with site.client() as client:
        found = await ADAPTERS[ats]().fetch(client, company(ats))
    assert len(found) == 3 and not any(p.description_html for p in found)
    assert len(site.details) == asked


@pytest.mark.parametrize(
    ("ats", "field"),
    [("eightfold", x) for x in ("id", "name", "locations", "t_create", "canonicalPositionUrl")]
    + [("oracle", x) for x in ("Id", "Title", "PostedDate", "secondaryLocations")],
)
def test_a_missing_field_is_a_contract_failure(ats: str, field: str) -> None:
    data = sample(ats)
    jobs = data["positions"] if ats == "eightfold" else data["items"][0]["requisitionList"]
    del jobs[1][field]
    with pytest.raises(ContractError, match=rf"{field}: Field required \(x1\)"):
        ADAPTERS[ats]().parse(company(ats), data)


@pytest.mark.parametrize("ats", ["eightfold", "oracle"])
async def test_a_list_that_ends_early_closes_nothing(ats: str) -> None:
    """Pages that stop before the total would make the other jobs look closed."""
    full = sample(ats)
    board = full if ats == "eightfold" else full["items"][0]
    board["count" if ats == "eightfold" else "TotalJobsCount"] = 500
    empty = deepcopy(full)
    (empty if ats == "eightfold" else empty["items"][0])[
        "positions" if ats == "eightfold" else "requisitionList"
    ] = []
    site = Site(ats)
    site.pages = lambda start: empty if start else full
    async with site.client() as client:
        with pytest.raises(ContractError, match="of 500 jobs"):
            await ADAPTERS[ats]().fetch(client, company(ats))
    assert (site.lists, site.details) == (2, [])


@pytest.mark.parametrize("ats", ["eightfold", "oracle"])
def test_a_wrong_shape_is_a_contract_failure(ats: str) -> None:
    wrongs: list[Any] = [[], {}, {"items": []}]
    for wrong in wrongs:
        with pytest.raises(ContractError):
            ADAPTERS[ats]().parse(company(ats), wrong)


def test_the_slug_has_two_parts() -> None:
    for text in (
        "oracle:\n  - {name: X, board_slug: example.com}\n",
        "lever:\n  - {name: X, board_slug: example.com/x}\n",
        "oracle:\n  - {name: X, board_slug: example.com/x/y}\n",
    ):
        with pytest.raises(WatchlistError, match="board_slug"):
            parse(text)
    urls = {e.ats: e.url for e in load() if e.ats in SLUGS}
    assert urls["eightfold"] == "https://explore.jobs.netflix.net/careers"
    assert urls["oracle"].endswith("/hcmUI/CandidateExperience/en/sites/CX_1/jobs")


@pytest.fixture
def clean(engine: Engine) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            for table in (Posting, Run, Company):
                s.execute(delete(table))
            s.commit()

    wipe()
    yield engine
    wipe()


@pytest.mark.parametrize("ats", ["eightfold", "oracle"])
async def test_the_next_run_keeps_what_the_description_said(clean: Engine, ats: str) -> None:
    sync(clean, parse(f"{ats}:\n  - {{name: Example Corp, board_slug: {SLUGS[ats]}}}\n"))
    site = Site(ats)

    async def run() -> list[tuple[Any, ...]]:
        _, report = await run_pipeline(clean, [ats], client=site.client())
        assert report.status == "succeeded"
        with Session(clean) as s:
            rows = s.scalars(select(Posting).order_by(Posting.title))
            return [
                (p.title, p.skills, p.experience_min, p.description_text, p.status) for p in rows
            ]

    before = await run()
    assert len(before) == 2 and all({"Kubernetes", "Terraform"} <= set(x[1]) for x in before)
    asked = len(site.details)
    assert await run() == before
    assert len(site.details) == asked == 2


async def test_an_unknown_site(monkeypatch: pytest.MonkeyPatch) -> None:
    async with PoliteClient(
        user_agent="jobops-test",
        max_attempts=1,
        rate_overrides={"oracle": 1000},
        transport=httpx.MockTransport(lambda request: httpx.Response(404)),
    ) as client:
        client.configure_source("oracle", 1)
        with pytest.raises(FetchError):
            await OracleAdapter().fetch(client, company("oracle"))
