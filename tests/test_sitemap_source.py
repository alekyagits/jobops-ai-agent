"""Career sites read from their sitemap, against made-up pages in the real shape (JOB-140)."""

from __future__ import annotations

import json
from collections.abc import Iterator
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
from jobops.postings.us_places import STATES
from jobops.settings import get_settings
from jobops.sources import (
    CompanyTarget,
    ContractError,
    FetchError,
    PoliteClient,
    SitemapAdapter,
    SourcePosting,
)
from jobops.sources.sitemap import job_page
from jobops.watchlist import WatchlistError, load, parse, sync

pytestmark = pytest.mark.anyio

HOST = "https://jobs.example.com"
PAGE = (Path(__file__).parent / "fixtures" / "sitemap" / "job.html").read_text(encoding="utf-8")
COMPANY = CompanyTarget("Example Corp", "jobs.example.com/sitemap.xml", regions=("us",))
AUSTIN = {"addressLocality": "Austin", "addressRegion": "TX", "addressCountry": "US"}
PUNE = {"addressLocality": "Pune", "addressRegion": "MH", "addressCountry": "IN"}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def in_the_us(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("JOBOPS_REGIONS", '["india", "us"]')
    monkeypatch.setenv("JOBOPS_TARGET_LOCATIONS", '["Austin, TX", "Pune, India"]')
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def job(title: str, *places: dict[str, str], **more: Any) -> str:
    data = {
        "@type": "JobPosting",
        "title": title,
        "datePosted": "12/24/2026",
        "description": f"<p>{title}: Kubernetes and Terraform, 2+ years of experience.</p>",
        "jobLocation": [{"@type": "Place", "address": place} for place in places],
        **more,
    }
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


def urls(*paths: str) -> str:
    return "<urlset>" + "".join(f"<url><loc>{HOST}{p}</loc></url>" for p in paths) + "</urlset>"


class Site:
    """A career site: what is at each path, and what was asked for."""

    def __init__(self, pages: dict[str, str | int]) -> None:
        self.pages, self.asked = pages, list[str]()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private/\n")
        assert request.url.host == "jobs.example.com"
        self.asked.append(request.url.path)
        page = self.pages.get(request.url.path, 404)
        if isinstance(page, int):
            return httpx.Response(page)
        return httpx.Response(200, text=page)

    @property
    def jobs_asked(self) -> list[str]:
        return [path for path in self.asked if "/job" in path]

    def client(self) -> PoliteClient:
        client = PoliteClient(
            user_agent="jobops-test",
            max_attempts=1,
            rate_overrides={"sitemap": 1000},
            transport=httpx.MockTransport(self),
        )
        client.configure_source("sitemap", 1)
        return client

    async def fetch(self) -> list[SourcePosting]:
        async with self.client() as client:
            return await SitemapAdapter().fetch(client, COMPANY)


@pytest.mark.parametrize(
    ("path", "id_", "title"),
    [
        ("/us/en/job/R1120898/Cloud-Engineer", "R1120898", "Cloud Engineer"),
        ("/global/en/job/CISC203EXTERNAL", None, None),
        ("/global/en/job/ABC2033410EXTERNAL/SRE", "ABC2033410EXTERNAL", "SRE"),
        ("/en-us/job-detail/26042899/devops-engineer-dallas", "26042899", "devops engineer dallas"),
        ("/en/job/santa-clara/devops-engineer/47263/104350669984", "104350669984", None),
        ("/en/job/ai-engineer-in-waco-tx-jid-514", "514", "ai engineer in waco tx"),
        ("/en/category/engineering-jobs/47263/9376336/1", None, None),
    ],
)
def test_job_addresses(path: str, id_: str | None, title: str | None) -> None:
    page = job_page(HOST + path)
    assert (page.id if page else None) == (f"jobs.example.com/{id_}" if id_ else None)
    if page and title:
        assert page.title == title


def test_fields() -> None:
    page = job_page(f"{HOST}/job/1000001/DevOps-Engineer")
    [posting] = SitemapAdapter().parse(COMPANY, {"page": page, "html": PAGE})
    assert posting.title == "DevOps Engineer & Automation"
    assert posting.locations == ("Austin, Texas, United States",)
    assert posting.posted_at == datetime(2026, 12, 24, tzinfo=UTC)
    assert posting.url == f"{HOST}/job/1000001/DevOps-Engineer"
    assert from_source(posting).description_text == (
        "Run Kubernetes with Terraform. 2+ years of experience."
    )


@pytest.mark.parametrize(
    ("places", "labels"),
    [
        ([{"addressLocality": "Tel Aviv", "addressRegion": "05", "addressCountry": "IL"}],
         ("Tel Aviv, Israel",)),
        ([{"addressLocality": "Lyon", "addressCountry": "FR"}], ("Lyon, country FR",)),
        ([{"addressLocality": "Work\u00a0at Home", "addressRegion": "Texas",
           "addressCountry": "United States"}], ("Remote, TX, United States",)),
        ([{"addressLocality": "Work At Home", "addressRegion": state, "addressCountry": "US"}
          for state in list(STATES)[:11]], ("Remote, United States",)),
    ],
)  # fmt: skip
def test_places(places: list[dict[str, str]], labels: tuple[str, ...]) -> None:
    page = job_page(f"{HOST}/job/1000001/SRE")
    [posting] = SitemapAdapter().parse(COMPANY, {"page": page, "html": job("SRE", *places)})
    assert from_source(posting).locations == labels


async def test_only_fitting_jobs_of_the_region_are_read() -> None:
    site = Site(
        {
            "/sitemap.xml": f"<sitemapindex><sitemap><loc>{HOST}/a.xml</loc></sitemap>"
            "<sitemap><loc>https://elsewhere.example.org/b.xml</loc></sitemap></sitemapindex>",
            "/a.xml": urls(
                "/about",
                "/job/10001/Store-Cashier",
                "/job/10002/DevOps-Engineer",
                "/job/10003/Cloud-Engineer",
                "/job/10004/Pharmacy-Technician-Front-End",
                "/job/10005/Site-Reliability-Engineer",
            ),
            "/job/10002/DevOps-Engineer": job("DevOps Engineer", AUSTIN),
            "/job/10003/Cloud-Engineer": job("Cloud Engineer", PUNE),
        }
    )
    assert [p.title for p in await site.fetch()] == ["DevOps Engineer"]
    # The newest first; 10005 has closed
    assert [path.split("/")[2] for path in site.jobs_asked] == ["10005", "10003", "10002"]


async def test_a_run_reads_a_limited_number_of_pages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(SitemapAdapter, "pages_per_run", 2)
    paths = [f"/job/1000{n}/SRE" for n in range(5)]
    site = Site({"/sitemap.xml": urls(*paths), **{p: job("SRE", AUSTIN) for p in paths}})
    assert len(await site.fetch()) == 2


async def test_a_refusal_is_not_worked_around() -> None:
    paths = [f"/job/1000{n}/SRE" for n in range(5)]
    site = Site({"/sitemap.xml": urls(*paths), **{p: 403 for p in paths}})
    assert await site.fetch() == []
    assert len(site.jobs_asked) == 1
    with pytest.raises(FetchError):
        await Site({"/sitemap.xml": 403}).fetch()
    private = Site({"/sitemap.xml": urls("/private/job/10001/SRE")})
    assert await private.fetch() == [] and not private.jobs_asked


@pytest.mark.parametrize("text", ["<html></html>", "<urlset></urlset>", urls("/about")])
async def test_a_sitemap_without_jobs_is_a_contract_failure(text: str) -> None:
    with pytest.raises(ContractError):
        await Site({"/sitemap.xml": text}).fetch()


@pytest.mark.parametrize("field", ["title", "description", "jobLocation", "@type"])
async def test_pages_in_a_new_shape_are_a_contract_failure(field: str) -> None:
    page = job("SRE", AUSTIN).replace(f'"{field}":', '"other":')
    paths = [f"/job/1000{n}/SRE" for n in range(3)]
    with pytest.raises(ContractError, match="none of 3 job pages"):
        await Site({"/sitemap.xml": urls(*paths), **dict.fromkeys(paths, page)}).fetch()
    # One odd page among good ones is left out
    pages = {**dict.fromkeys(paths, page), paths[0]: job("SRE", AUSTIN)}
    assert len(await Site({"/sitemap.xml": urls(*paths), **pages}).fetch()) == 1


def test_the_slug_is_an_address() -> None:
    with pytest.raises(WatchlistError, match="host/path"):
        parse("sitemap:\n  - {name: X, board_slug: example.com}\n")
    entries = [e for e in load() if e.ats == "sitemap"]
    assert len(entries) == 8 and all(e.regions == ("us",) for e in entries)
    assert [e.name for e in entries if not e.enabled] == ["Bank of America"]  # it refused
    assert {e.name: e.url for e in entries}["AT&T"] == "https://www.att.jobs/"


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


async def test_each_page_is_read_once(clean: Engine) -> None:
    sync(clean, parse(f"sitemap:\n  - {{name: Example Corp, board_slug: {COMPANY.board_slug}, "
                      "regions: [us]}\n"))  # fmt: skip
    paths = ["/job/10001/SRE", "/job/10002/Cloud-Engineer", "/job/10003/DevOps-Engineer"]
    site = Site(
        {
            "/sitemap.xml": urls(*paths),
            paths[0]: job("SRE", AUSTIN),
            paths[1]: job("Cloud Engineer", PUNE),
            paths[2]: job("DevOps Engineer", AUSTIN, jobLocationType="TELECOMMUTE"),
        }
    )

    async def run() -> list[tuple[Any, ...]]:
        _, report = await run_pipeline(clean, ["sitemap"], client=site.client())
        assert report.status == "succeeded"
        with Session(clean) as s:
            rows = s.scalars(select(Posting).order_by(Posting.title))
            return [
                (p.title, p.locations, p.work_mode, p.skills, p.experience_min, p.posted_at,
                 p.description_text, p.status)
                for p in rows
            ]  # fmt: skip

    before = await run()
    assert [(row[0], row[-1]) for row in before] == [("SRE", "new")]
    assert len(site.jobs_asked) == 3
    assert await run() == before
    assert len(site.jobs_asked) == 3

    site.pages["/sitemap.xml"] = urls(*paths[1:])
    await run()
    await run()
    after = await run()
    assert after[0][-1] == "closed" and len(site.jobs_asked) == 3
