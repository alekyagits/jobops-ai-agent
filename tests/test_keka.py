"""Keka adapter against a saved sample response (fake company, real field shape)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest

from jobops.postings import from_source
from jobops.sources import (
    ADAPTERS,
    CompanyTarget,
    ContractError,
    FetchError,
    KekaAdapter,
    PoliteClient,
)
from jobops.sources.keka import _experience  # pyright: ignore[reportPrivateUsage]

pytestmark = pytest.mark.anyio

SAMPLE = Path(__file__).parent / "fixtures" / "keka" / "jobs.json"
COMPANY = CompanyTarget(name="Example Corp", board_slug="examplecorp")
TENANT = "00000000-0000-4000-8000-000000000001"
PAGE = f"<script>fetch('/ats/documents/{TENANT}/careerportal/abc.html')</script>"
#: What Keka answered on 2026-12-15: only the careers pages are open.
ROBOTS = "User-agent: *\nDisallow: /\nAllow: /careers\nAllow: /careers/\n"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def sample() -> list[dict[str, Any]]:
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


def client(page: httpx.Response, jobs: httpx.Response, seen: list[str]) -> PoliteClient:
    def portal(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "examplecorp.keka.com"
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=ROBOTS)
        seen.append(request.url.path)
        if request.url.path == "/careers/":
            return page
        if request.url.path == f"/careers/api/embedjobs/default/active/{TENANT}":
            return jobs
        return httpx.Response(200, text="<html>Forbidden</html>")

    return PoliteClient(
        user_agent="jobops-test",
        max_attempts=1,
        rate_overrides={"keka": 1000},
        transport=httpx.MockTransport(portal),
    )


async def fetch(page: httpx.Response, jobs: httpx.Response, seen: list[str] | None = None) -> int:
    async with client(page, jobs, seen if seen is not None else []) as c:
        c.configure_source("keka", 1)
        return len(await KekaAdapter().fetch(c, COMPANY))


def test_parse_sample(sample: list[dict[str, Any]]) -> None:
    platform, qa, support = KekaAdapter().parse(COMPANY, sample)

    assert platform.external_id == "examplecorp-1001"
    assert platform.title == "Platform Engineer"
    assert platform.url == "https://examplecorp.keka.com/careers/jobdetails/1001"
    assert platform.locations == ("Bengaluru, India", "Hyderabad, India")
    assert platform.departments == ("Engineering",)
    assert platform.posted_at == datetime(2026, 12, 11, 12, 45, 3, 660000, tzinfo=UTC)
    assert platform.raw["skillNames"] == ["Kubernetes"]

    assert qa.locations == ("Remote, India",)  # the sample's city is "."
    assert support.departments == () and support.experience is None


def test_the_experience_field_beats_numbers_in_the_text(sample: list[dict[str, Any]]) -> None:
    platform, qa, _ = (from_source(p) for p in KekaAdapter().parse(COMPANY, sample))
    assert (platform.experience_min, platform.experience_max) == (2, 4)  # not the 20 years
    assert (qa.experience_min, qa.experience_max) == (5, None)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("5+", "5+ years"),
        ("2--4", "2-4 years"),
        ("1 ", "1 years"),
        ("4-8years", "4-8 years"),
        ("3 to 6 years", "3 to 6 years"),
        ("6 months", "6 months"),
        ("Freshers", "Freshers"),
        ("", None),
        (None, None),
    ],
)
def test_experience_gets_a_unit(value: str | None, expected: str | None) -> None:
    assert _experience(value) == expected


@pytest.mark.parametrize("name", ["id", "title", "description", "jobLocations", "publishedOn"])
def test_contract_detects_a_missing_field(sample: list[dict[str, Any]], name: str) -> None:
    del sample[1][name]  # one job is enough
    with pytest.raises(ContractError, match=rf"{name}: Field required \(x1\)"):
        KekaAdapter().parse(COMPANY, sample)


@pytest.mark.parametrize(
    ("name", "value"),
    [("id", "abc"), ("jobLocations", "Bengaluru"), ("publishedOn", "last week"), ("title", None)],
)
def test_contract_detects_a_changed_type(
    sample: list[dict[str, Any]], name: str, value: object
) -> None:
    sample[0][name] = value
    with pytest.raises(ContractError, match=name):
        KekaAdapter().parse(COMPANY, sample)


def test_contract_detects_a_renamed_location_field(sample: list[dict[str, Any]]) -> None:
    for job in sample:
        for loc in job["jobLocations"]:
            loc["cityName"] = loc.pop("city")
    with pytest.raises(ContractError, match=r"jobLocations\.city: Field required \(x4\)"):
        KekaAdapter().parse(COMPANY, sample)


def test_contract_detects_a_new_envelope(sample: list[dict[str, Any]]) -> None:
    with pytest.raises(ContractError, match="job list"):
        KekaAdapter().parse(COMPANY, {"data": sample})


def test_contract_error_does_not_quote_the_posting(sample: list[dict[str, Any]]) -> None:
    sample[0]["publishedOn"] = "SECRET TEXT"
    with pytest.raises(ContractError) as err:
        KekaAdapter().parse(COMPANY, sample)
    assert "SECRET" not in str(err.value)


def test_no_open_jobs_is_not_a_contract_failure() -> None:
    assert KekaAdapter().parse(COMPANY, []) == []


def test_registered_and_documented() -> None:
    assert ADAPTERS["keka"] is KekaAdapter
    doc = KekaAdapter.__doc__ or ""
    assert "GET https://{board_slug}.keka.com/careers/api/embedjobs/default/active/" in doc


async def test_fetch_reads_the_tenant_then_the_jobs() -> None:
    seen: list[str] = []
    found = await fetch(
        httpx.Response(200, text=PAGE), httpx.Response(200, content=SAMPLE.read_bytes()), seen
    )
    assert found == 3
    assert seen == ["/careers/", f"/careers/api/embedjobs/default/active/{TENANT}"]


async def test_company_without_a_portal_is_a_plain_fetch_error() -> None:
    page = httpx.Response(302, headers={"Location": "/careers/Content/403.html"})
    with pytest.raises(FetchError, match="no public careers page"):
        await fetch(page, httpx.Response(200, json=[]))


async def test_careers_page_without_a_tenant_breaks_the_contract() -> None:
    with pytest.raises(ContractError, match="no tenant id"):
        await fetch(httpx.Response(200, text="<html></html>"), httpx.Response(200, json=[]))


async def test_html_instead_of_json_breaks_the_contract() -> None:
    with pytest.raises(ContractError, match="not JSON"):
        await fetch(httpx.Response(200, text=PAGE), httpx.Response(200, text="<html>"))
