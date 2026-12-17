"""Greenhouse adapter against a saved sample response (fake company, real field shape)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx2 as httpx
import pytest
from sqlalchemy import Engine, delete
from sqlalchemy.orm import Session

from jobops.db.models import Company, Run
from jobops.ingest import raw_fetches_for, run_pipeline
from jobops.sources import ADAPTERS, CompanyTarget, GreenhouseAdapter, PoliteClient
from jobops.watchlist import Entry, sync

pytestmark = pytest.mark.anyio

SAMPLE = Path(__file__).parent / "fixtures" / "greenhouse" / "jobs.json"
COMPANY = CompanyTarget(name="Example Corp", board_slug="examplecorp", company_id=None)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def sample() -> dict[str, object]:
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


def board(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/robots.txt":
        return httpx.Response(404)
    if request.url.path == "/v1/boards/examplecorp/jobs":
        assert request.url.params["content"] == "true"
        return httpx.Response(200, content=SAMPLE.read_bytes())
    return httpx.Response(404, json={"status": 404, "error": "Job not found"})


def client() -> PoliteClient:
    return PoliteClient(
        user_agent="jobops-test",
        max_attempts=1,
        rate_overrides={"greenhouse": 1000},
        transport=httpx.MockTransport(board),
    )


def test_parse_sample(sample: dict[str, object]) -> None:
    postings = GreenhouseAdapter().parse(COMPANY, sample)

    assert [p.external_id for p in postings] == ["1001", "1002"]  # blank title skipped
    sre, auto = postings

    assert sre.title == "Site Reliability Engineer"
    assert sre.company == "Example Corp"
    assert sre.url == "https://job-boards.greenhouse.io/examplecorp/jobs/1001"
    assert sre.locations == ("Bengaluru, India", "Hyderabad, India")  # deduped
    assert sre.departments == ("Infrastructure",)
    assert sre.posted_at == datetime(2026, 11, 28, 14, 0, tzinfo=UTC)
    assert sre.updated_at == datetime(2026, 12, 1, 15, 15, tzinfo=UTC)
    assert (
        sre.description_html == "<p>Run <strong>Kubernetes</strong> &amp; Terraform at scale.</p>"
    )
    assert sre.raw["requisition_id"] == "EX-1"

    assert auto.locations == ("Remote - India",)
    assert auto.workplace_type is None  # Greenhouse has no flag; the text says it
    assert auto.posted_at == auto.updated_at  # no first_published: falls back
    assert auto.description_html is None


def test_parse_rejects_wrong_shape() -> None:
    with pytest.raises(ValueError, match="no 'jobs' list"):
        GreenhouseAdapter().parse(COMPANY, {"error": "nope"})


def test_registered_and_documented() -> None:
    assert ADAPTERS["greenhouse"] is GreenhouseAdapter
    doc = GreenhouseAdapter.__doc__ or ""
    assert "GET https://boards-api.greenhouse.io/v1/boards/{board_slug}/jobs" in doc


async def test_fetch_uses_the_board_endpoint() -> None:
    async with client() as c:
        c.configure_source("greenhouse", 1)
        postings = await GreenhouseAdapter().fetch(c, COMPANY)
    assert len(postings) == 2


async def test_pipeline_run_stores_raw_and_counts(engine: Engine) -> None:
    with Session(engine) as s:
        s.execute(delete(Company))
        s.commit()
    sync(
        engine,
        [
            Entry(name="Example Corp", board_slug="examplecorp", ats="greenhouse"),
            Entry(name="Gone Corp", board_slug="gonecorp", ats="greenhouse"),
            Entry(name="Paused", board_slug="paused", ats="greenhouse", enabled=False, note="x"),
        ],
    )
    run_id, report = await run_pipeline(engine, ["greenhouse"], client=client())

    assert report.status == "partial"
    assert report.counts == {
        "greenhouse": {
            "fetched": 2,
            "outside": 0,
            "new": 2,
            "closed": 0,
            "errors": 1,
            "changed": 0,
            "calls": 2,
        }
    }
    rows = raw_fetches_for(engine, run_id, "greenhouse")
    assert sorted(r.status_code for r in rows) == [200, 404]  # paused company not fetched
    with Session(engine) as s:
        assert s.get_one(Run, run_id).status == "partial"


async def test_pipeline_rejects_unknown_source(engine: Engine) -> None:
    with pytest.raises(ValueError, match="no adapter"):
        await run_pipeline(engine, ["workday"], client=client())
