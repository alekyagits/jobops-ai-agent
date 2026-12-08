"""Ashby adapter against a saved sample response (fake company, real field shape)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from jobops.sources import ADAPTERS, AshbyAdapter, CompanyTarget, FetchError, PoliteClient

pytestmark = pytest.mark.anyio

SAMPLE = Path(__file__).parent / "fixtures" / "ashby" / "job-board.json"
COMPANY = CompanyTarget(name="Example Corp", board_slug="examplecorp")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def sample() -> dict[str, Any]:
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


def board(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/robots.txt":
        return httpx.Response(401, text="Unauthorized")  # what Ashby really answers
    if request.url.path == "/posting-api/job-board/examplecorp":
        return httpx.Response(200, content=SAMPLE.read_bytes())
    return httpx.Response(404, text="Not Found")


def client() -> PoliteClient:
    return PoliteClient(
        user_agent="jobops-test",
        max_attempts=1,
        rate_overrides={"ashby": 1000},
        transport=httpx.MockTransport(board),
    )


def test_parse_sample(sample: dict[str, Any]) -> None:
    postings = AshbyAdapter().parse(COMPANY, sample)

    # unlisted job and job without an id are skipped
    assert [p.title for p in postings] == ["Software Engineer, Backend", "AI Engineer"]
    backend, ai = postings

    assert backend.external_id == "7d1e2f30-aaaa-4bbb-8ccc-000000000001"
    assert (
        backend.url == "https://jobs.ashbyhq.com/examplecorp/7d1e2f30-aaaa-4bbb-8ccc-000000000001"
    )
    assert backend.locations == ("Bengaluru", "Hyderabad")  # deduped
    assert backend.workplace_type == "hybrid"
    assert backend.departments == ("Engineering", "Payments")
    assert backend.posted_at == datetime(2026, 12, 2, 6, 30, tzinfo=UTC)
    assert (
        backend.description_html == "<p>Build payment APIs in <strong>Go</strong> and Python.</p>"
    )
    assert backend.raw["workplaceType"] == "Hybrid"

    assert ai.locations == ("Remote - India",)
    assert ai.workplace_type == "remote"
    assert ai.departments == ("Research",)
    assert ai.posted_at is None
    assert ai.description_html is None


def test_parse_rejects_wrong_shape() -> None:
    with pytest.raises(ValueError, match="no 'jobs' list"):
        AshbyAdapter().parse(COMPANY, ["not", "a", "board"])


def test_registered_and_documented() -> None:
    assert ADAPTERS["ashby"] is AshbyAdapter
    doc = AshbyAdapter.__doc__ or ""
    assert "GET https://api.ashbyhq.com/posting-api/job-board/{board_slug}" in doc


async def test_fetch_with_401_robots_is_allowed() -> None:
    async with client() as c:
        c.configure_source("ashby", 1)
        postings = await AshbyAdapter().fetch(c, COMPANY)
    assert len(postings) == 2


async def test_unknown_board_is_a_fetch_error() -> None:
    async with client() as c:
        c.configure_source("ashby", 1)
        with pytest.raises(FetchError) as info:
            await AshbyAdapter().fetch(c, CompanyTarget(name="Nope", board_slug="nope"))
    assert info.value.status_code == 404
