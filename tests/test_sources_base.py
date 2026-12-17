"""Adapter fan-out: one failing source or company never stops the rest."""

from __future__ import annotations

import importlib
import inspect
import pkgutil

import httpx2 as httpx
import pytest

import jobops.sources
from jobops.sources import (
    CompanyTarget,
    ContractError,
    FetchError,
    PoliteClient,
    SourceAdapter,
    SourcePosting,
    collect_all,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class GoodSource(SourceAdapter):
    """Test source.

    Endpoints:
        GET https://good.example.com/{slug}/jobs
    """

    name = "good"

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        data = await client.get(self.name, f"https://good.example.com/{company.board_slug}/jobs")
        return [
            SourcePosting(
                source=self.name,
                external_id=str(job["id"]),
                title=job["title"],
                company=company.name,
                url=f"https://good.example.com/{company.board_slug}/{job['id']}",
            )
            for job in data.json()["jobs"]
        ]


class DownSource(SourceAdapter):
    """Always fails at the HTTP level.

    Endpoints:
        GET https://down.example.com/jobs
    """

    name = "down"

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        await client.get(self.name, "https://down.example.com/jobs")
        return []


class BuggySource(SourceAdapter):
    """Has a parser bug.

    Endpoints:
        none
    """

    name = "buggy"

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        raise KeyError("title")


class DriftedSource(SourceAdapter):
    """Answers in a new shape for one company.

    Endpoints:
        none
    """

    name = "drifted"

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        if company.name == "Acme":
            raise ContractError("title: Field required (x3)")
        return [SourcePosting("drifted", "1", "SRE", company.name, "https://example.com/1")]


def handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/robots.txt":
        return httpx.Response(404)
    if request.url.host == "down.example.com":
        return httpx.Response(503)
    if request.url.path.startswith("/missing"):
        return httpx.Response(404)
    return httpx.Response(
        200, json={"jobs": [{"id": 1, "title": "SRE"}, {"id": 2, "title": "SDE"}]}
    )


def make_client() -> PoliteClient:
    return PoliteClient(
        user_agent="jobops-test",
        max_attempts=2,
        rate_overrides={"good": 1000, "down": 1000, "buggy": 1000},
        transport=httpx.MockTransport(handler),
        backoff=lambda _s: 0,
    )


async def test_failing_sources_do_not_stop_the_run() -> None:
    acme = CompanyTarget(name="Acme", board_slug="acme")
    async with make_client() as client:
        report = await collect_all(
            client,
            [(GoodSource(), [acme]), (DownSource(), [acme]), (BuggySource(), [acme])],
        )
    assert report.results["good"].fetched == 2
    assert (
        report.results["down"].errors
        and "gave up after 2 attempts" in (report.results["down"].errors[0])
    )
    assert "unexpected KeyError" in report.results["buggy"].errors[0]
    assert {n: r.checked for n, r in report.results.items()} == {
        "good": {"Acme"},
        "down": set(),
        "buggy": set(),
    }
    assert report.status == "partial"
    assert report.counts == {
        "good": {
            "fetched": 2,
            "outside": 0,
            "new": 0,
            "closed": 0,
            "errors": 0,
            "changed": 0,
            "calls": 1,
        },
        "down": {
            "fetched": 0,
            "outside": 0,
            "new": 0,
            "closed": 0,
            "errors": 1,
            "changed": 0,
            "calls": 2,
        },
        "buggy": {
            "fetched": 0,
            "outside": 0,
            "new": 0,
            "closed": 0,
            "errors": 1,
            "changed": 0,
            "calls": 0,
        },
    }


async def test_one_failing_company_does_not_stop_its_source() -> None:
    companies = [
        CompanyTarget(name="Missing", board_slug="missing"),
        CompanyTarget(name="Acme", board_slug="acme"),
    ]
    async with make_client() as client:
        report = await collect_all(client, [(GoodSource(), companies)])
    result = report.results["good"]
    assert result.fetched == 2
    assert result.errors == ["Missing: good: HTTP 404 from https://good.example.com/missing/jobs"]
    assert result.checked == {"Acme"}  # Missing's jobs must not count as gone (JOB-33)
    assert report.status == "partial"


async def test_contract_failure_raises_an_alert_and_the_run_goes_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    companies = [CompanyTarget("Acme", "acme"), CompanyTarget("Example Corp", "example")]
    async with make_client() as client:
        report = await collect_all(
            client, [(DriftedSource(), companies), (GoodSource(), companies[:1])]
        )
    alert = next(r for r in caplog.records if getattr(r, "alert", None) == "source_contract")
    assert alert.levelname == "ERROR"
    assert (vars(alert)["source"], vars(alert)["company"]) == ("drifted", "Acme")
    result = report.results["drifted"]
    assert result.errors == ["Acme: contract failure: title: Field required (x3)"]
    assert (result.fetched, result.checked) == (1, {"Example Corp"})  # Acme closes nothing
    assert report.results["good"].fetched == 2
    assert report.status == "partial"


async def test_all_sources_failing_marks_run_failed() -> None:
    acme = CompanyTarget(name="Acme", board_slug="acme")
    async with make_client() as client:
        report = await collect_all(client, [(DownSource(), [acme])])
    assert report.status == "failed"


async def test_clean_run_succeeds() -> None:
    async with make_client() as client:
        report = await collect_all(client, [(GoodSource(), [CompanyTarget("Acme", "acme")])])
    assert report.status == "succeeded"


def test_fetch_error_keeps_url_and_status() -> None:
    err = FetchError("x", url="https://a", status_code=500)
    assert (err.url, err.status_code) == ("https://a", 500)


def test_every_adapter_documents_its_endpoints() -> None:
    """Acceptance: exact endpoint paths live in each adapter's docstring."""
    for mod in pkgutil.walk_packages(jobops.sources.__path__, "jobops.sources."):
        importlib.import_module(mod.name)
    adapters = [
        cls
        for cls in _all_subclasses(SourceAdapter)
        if cls.__module__.startswith("jobops.sources") and not inspect.isabstract(cls)
    ]
    for cls in [*adapters, GoodSource, DownSource]:
        doc = inspect.getdoc(cls) or ""
        assert "Endpoints:" in doc, f"{cls.__name__} must list its endpoints"


def _all_subclasses(cls: type[SourceAdapter]) -> list[type[SourceAdapter]]:
    out: list[type[SourceAdapter]] = []
    for sub in cls.__subclasses__():
        out += [sub, *_all_subclasses(sub)]
    return out
