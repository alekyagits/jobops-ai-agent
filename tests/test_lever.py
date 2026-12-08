"""Lever adapter against a saved sample response (fake company, real field shape)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from jobops.sources import ADAPTERS, CompanyTarget, LeverAdapter, PoliteClient
from jobops.sources import lever as lever_module

pytestmark = pytest.mark.anyio

SAMPLE = Path(__file__).parent / "fixtures" / "lever" / "postings.json"
COMPANY = CompanyTarget(name="Example Corp", board_slug="examplecorp")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def sample() -> list[dict[str, Any]]:
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


def test_parse_sample(sample: list[dict[str, Any]]) -> None:
    postings = LeverAdapter().parse(COMPANY, sample)

    assert [p.title for p in postings] == ["DevOps Engineer", "QA Automation Engineer"]
    devops, qa = postings  # the third entry has no title and is skipped

    assert devops.external_id == "0f6b1c3e-1111-4a2b-9c3d-000000000001"
    assert devops.url.startswith("https://jobs.lever.co/examplecorp/")
    assert devops.locations == ("Bengaluru", "Hyderabad")
    assert devops.workplace_type == "hybrid"
    assert devops.departments == ("Engineering", "Platform")
    assert devops.posted_at == datetime.fromtimestamp(1796800000, tz=UTC)
    assert devops.description_html == (
        "<div>Build and run our CI/CD platform.</div>\n"
        "<h3>What you'll do:</h3>\n"
        "<ul><li>Own Terraform modules</li><li>Run Kubernetes</li></ul>\n"
        "<h3>You have:</h3>\n"
        "<ul><li>1-3 years with Linux and Python</li></ul>\n"
        "<div>Example Corp is an equal opportunity employer.</div>"
    )
    assert devops.raw["workplaceType"] == "hybrid"

    assert qa.locations == ("Remote - India",)
    assert qa.workplace_type == "remote"
    assert qa.departments == ("Engineering",)  # department == team, kept once
    assert qa.posted_at is None
    assert qa.description_html is None


def test_parse_rejects_wrong_shape() -> None:
    with pytest.raises(ValueError, match="not a list"):
        LeverAdapter().parse(COMPANY, {"ok": False, "error": "Document not found"})


def test_registered_and_documented() -> None:
    assert ADAPTERS["lever"] is LeverAdapter
    assert "GET https://api.lever.co/v0/postings/{board_slug}" in (LeverAdapter.__doc__ or "")


async def test_fetch_pages_until_a_short_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lever_module, "PAGE_SIZE", 2)
    pages: list[tuple[str, str]] = []
    rows = json.loads(SAMPLE.read_text(encoding="utf-8"))[:2]

    def board(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\nCrawl-delay: 1\n")
        params = request.url.params
        assert (request.url.path, params["mode"]) == ("/v0/postings/examplecorp", "json")
        pages.append((params["limit"], params["skip"]))
        skip = int(params["skip"])
        # pages: 2 rows, 2 rows, then 1 row (short page ends the loop)
        batch = [*rows, *rows, rows[0]][skip : skip + 2]
        renamed = [{**r, "id": f"{r['id']}-{skip + i}"} for i, r in enumerate(batch)]
        return httpx.Response(200, json=renamed)

    async with PoliteClient(
        user_agent="jobops-test",
        rate_overrides={"lever": 1000},
        transport=httpx.MockTransport(board),
    ) as client:
        client.configure_source("lever", 1)
        postings = await LeverAdapter().fetch(client, COMPANY)

    assert pages == [("2", "0"), ("2", "2"), ("2", "4")]
    assert len(postings) == 5
    assert len({p.external_id for p in postings}) == 5


async def test_unknown_board_is_a_fetch_error() -> None:
    from jobops.sources import FetchError

    def board(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(404, json={"ok": False, "error": "Document not found"})

    async with PoliteClient(
        user_agent="jobops-test",
        max_attempts=1,
        rate_overrides={"lever": 1000},
        transport=httpx.MockTransport(board),
    ) as client:
        client.configure_source("lever", 1)
        with pytest.raises(FetchError) as info:
            await LeverAdapter().fetch(client, COMPANY)
    assert info.value.status_code == 404
