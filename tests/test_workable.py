"""Workable adapter against a made-up sample in the real field shape (JOB-23)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from jobops.postings.schema import from_source
from jobops.sources import (
    ADAPTERS,
    CompanyTarget,
    ContractError,
    FetchError,
    PoliteClient,
    WorkableAdapter,
)

pytestmark = pytest.mark.anyio

SAMPLE = Path(__file__).parent / "fixtures" / "workable" / "widget.json"
COMPANY = CompanyTarget(name="Example Corp", board_slug="examplecorp")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def sample() -> dict[str, Any]:
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


def widget(request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path == "/robots.txt":
        return httpx.Response(200, text="User-agent: *\nDisallow: ")
    if path.endswith("/accounts/examplecorp") and request.url.params["details"] == "true":
        return httpx.Response(200, content=SAMPLE.read_bytes())
    if path.endswith("/accounts/html"):
        return httpx.Response(200, text="<html>sorry</html>")
    return httpx.Response(404, text="Not Found")


def client() -> PoliteClient:
    return PoliteClient(
        user_agent="jobops-test",
        max_attempts=1,
        rate_overrides={"workable": 1000},
        transport=httpx.MockTransport(widget),
    )


def test_a_job_listed_once_per_place_becomes_one_posting(sample: dict[str, Any]) -> None:
    postings = WorkableAdapter().parse(COMPANY, sample)

    assert [p.external_id for p in postings] == ["AAAA000001", "AAAA000002", "AAAA000003"]
    devops = postings[0]
    assert devops.title == "DevOps Engineer"
    assert devops.url == "https://apply.workable.com/j/AAAA000001"
    assert devops.locations == ("Bengaluru, Karnataka, India", "Hyderabad, Telangana, India")
    assert [loc["city"] for loc in devops.raw["locations"]] == ["Bengaluru", "Hyderabad"]
    assert devops.departments == ("Engineering",)
    assert devops.posted_at == datetime(2026, 12, 2, tzinfo=UTC)
    assert devops.workplace_type is None  # the widget has no hybrid or onsite flag
    assert devops.description_html and "Kubernetes" in devops.description_html


def test_remote_jobs_and_hidden_cities(sample: dict[str, Any]) -> None:
    _, ai, qa = WorkableAdapter().parse(COMPANY, sample)
    assert (ai.locations, ai.workplace_type) == (("India",), "remote")
    assert (ai.departments, ai.description_html) == ((), None)
    assert qa.locations == ("India",)  # the company hides the city


def test_places_normalize_to_the_target_area(sample: dict[str, Any]) -> None:
    devops, ai, _ = map(from_source, WorkableAdapter().parse(COMPANY, sample))
    assert devops.locations == ("Bengaluru, India", "Hyderabad, India")
    assert (devops.experience_min, devops.experience_max) == (1, 3)  # read from the text
    assert (ai.locations, ai.work_mode) == (("Remote, India",), "remote")


@pytest.mark.parametrize("field", ["shortcode", "url", "locations", "published_on"])
def test_a_missing_field_is_a_contract_failure(sample: dict[str, Any], field: str) -> None:
    del sample["jobs"][1][field]
    with pytest.raises(ContractError, match=rf"{field}: Field required \(x1\)"):
        WorkableAdapter().parse(COMPANY, sample)


def test_wrong_shape_is_a_contract_failure_and_no_jobs_is_not() -> None:
    with pytest.raises(ContractError):
        WorkableAdapter().parse(COMPANY, ["not", "a", "board"])
    assert WorkableAdapter().parse(COMPANY, {"name": "Example Corp", "jobs": []}) == []


def test_registered_and_documented() -> None:
    assert ADAPTERS["workable"] is WorkableAdapter
    doc = WorkableAdapter.__doc__ or ""
    assert "GET https://apply.workable.com/api/v1/widget/accounts/{board_slug}" in doc


async def test_fetch() -> None:
    async with client() as c:
        c.configure_source("workable", 1)
        assert len(await WorkableAdapter().fetch(c, COMPANY)) == 3
        with pytest.raises(ContractError, match="not JSON"):
            await WorkableAdapter().fetch(c, CompanyTarget(name="Html", board_slug="html"))
        with pytest.raises(FetchError) as info:
            await WorkableAdapter().fetch(c, CompanyTarget(name="Nope", board_slug="nope"))
    assert info.value.status_code == 404
