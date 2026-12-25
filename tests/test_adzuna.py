"""Adzuna adapter against a saved sample response (fake companies, real field shape)."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from sqlalchemy import Engine, delete
from sqlalchemy.orm import Session

from jobops.db.models import Profile, Run
from jobops.ingest import RawFetchRecorder, raw_fetches_for, run_pipeline, start_run
from jobops.settings import get_settings
from jobops.sources import ADAPTERS, AdzunaAdapter, CompanyTarget, PoliteClient, collect_all
from jobops.sources.adzuna import calls_left, searches

pytestmark = pytest.mark.anyio

SAMPLE = Path(__file__).parent / "fixtures" / "adzuna" / "search.json"
SEARCH = CompanyTarget(
    name="DevOps Engineer in Hyderabad",
    board_slug="",
    what="DevOps Engineer",
    where="Hyderabad",
)
FAKE_ID = "test-app-id"
FAKE_KEY = "test-app-key-not-real"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def sample() -> dict[str, Any]:
    return json.loads(SAMPLE.read_text(encoding="utf-8"))


@pytest.fixture
def adzuna_on(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Switch the source on with fake keys, whatever the developer's .env says."""
    monkeypatch.setenv("JOBOPS_ADZUNA_ENABLED", "true")
    monkeypatch.setenv("ADZUNA_APP_ID", FAKE_ID)
    monkeypatch.setenv("ADZUNA_APP_KEY", FAKE_KEY)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _set(monkeypatch: pytest.MonkeyPatch, **env: str) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    get_settings.cache_clear()


def test_registered_and_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    assert ADAPTERS["adzuna"] is AdzunaAdapter
    _set(monkeypatch, JOBOPS_ADZUNA_ENABLED="false", ADZUNA_APP_ID=FAKE_ID, ADZUNA_APP_KEY=FAKE_KEY)
    try:
        assert not AdzunaAdapter.enabled()
    finally:
        get_settings.cache_clear()


@pytest.mark.parametrize(("app_id", "app_key"), [("", FAKE_KEY), (FAKE_ID, ""), (" ", " ")])
def test_switched_on_without_keys_stays_off(
    monkeypatch: pytest.MonkeyPatch, app_id: str, app_key: str
) -> None:
    _set(monkeypatch, JOBOPS_ADZUNA_ENABLED="true", ADZUNA_APP_ID=app_id, ADZUNA_APP_KEY=app_key)
    try:
        assert not AdzunaAdapter.enabled()
    finally:
        get_settings.cache_clear()


def test_on_with_flag_and_keys(adzuna_on: None) -> None:
    assert AdzunaAdapter.enabled()


def test_key_never_shows_in_settings_repr(adzuna_on: None) -> None:
    assert FAKE_KEY not in repr(get_settings())


def test_parse_sample(sample: dict[str, Any]) -> None:
    postings = AdzunaAdapter().parse(SEARCH, sample)

    # The third result has no company and the fourth no id: both skipped.
    assert [p.title for p in postings] == ["DevOps Engineer", "QA Automation Engineer"]
    devops, qa = postings

    assert devops.source == "adzuna"
    assert devops.external_id == "5000000001"
    assert devops.company == "Example Corp"  # the employer, not the search
    assert devops.url.startswith("https://www.adzuna.in/details/5000000001")
    assert devops.locations == ("Hyderabad, Telangana",)
    assert devops.posted_at == datetime(2026, 12, 13, 9, 48, 55, tzinfo=UTC)
    assert devops.departments == ("IT Jobs",)
    assert devops.workplace_type is None
    assert devops.description_html == (
        "<p>Build CI/CD &amp; run Kubernetes. 1-3 years with Linux and Python…</p>"
    )
    assert devops.raw["adref"] == "example-adref-1"

    assert qa.external_id == "5000000002"  # a numeric id becomes a string
    assert qa.locations == ("India",)
    assert (qa.posted_at, qa.departments, qa.description_html) == (None, (), None)


def test_parse_rejects_other_shapes() -> None:
    with pytest.raises(ValueError, match="not a search result page"):
        AdzunaAdapter().parse(SEARCH, [{"id": "1"}])


def test_parsed_locations_land_in_the_target_area(sample: dict[str, Any]) -> None:
    from jobops.postings import from_source

    devops = AdzunaAdapter().parse(SEARCH, sample)[0]
    assert from_source(devops).locations == ("Hyderabad, India",)


def test_searches_per_role_and_city_without_repeats() -> None:
    alice = (
        ["Software Engineer", "DevOps Engineer"],
        [
            {"city": "Hyderabad", "work_modes": ["onsite", "hybrid"]},
            {"city": "India", "work_modes": ["remote"]},
        ],
    )
    bob = (
        ["software engineer", "SRE"],
        [{"city": "Hyderabad", "work_modes": ["onsite"]}, {"city": "", "work_modes": ["remote"]}],
    )
    got = [(t.what, t.where) for t in searches([alice, bob])]
    assert got == [
        ("Software Engineer", "Hyderabad"),
        ("DevOps Engineer", "Hyderabad"),
        ("Software Engineer remote", "India"),
        ("DevOps Engineer remote", "India"),
        ("SRE", "Hyderabad"),
    ]
    assert searches([alice])[0].name == "Software Engineer in Hyderabad"


def _handler(seen: list[httpx.Request], sample: dict[str, Any]) -> Any:
    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "down.adzuna.test":
            return httpx.Response(503, text="busy")
        return httpx.Response(200, json=sample)

    return handle


async def test_fetch_sends_the_search_and_skips_robots(
    adzuna_on: None, sample: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    seen: list[httpx.Request] = []
    async with PoliteClient(
        user_agent="jobops-test",
        rate_overrides={"adzuna": 1000},
        transport=httpx.MockTransport(_handler(seen, sample)),
    ) as client:
        report = await collect_all(client, [(AdzunaAdapter(), [SEARCH])])

    assert [r.url.path for r in seen] == ["/v1/api/jobs/in/search/1"]  # no robots.txt
    params = seen[0].url.params
    assert params["app_id"] == FAKE_ID
    assert params["app_key"] == FAKE_KEY
    assert (params["what"], params["where"]) == ("DevOps Engineer", "Hyderabad")
    assert params["results_per_page"] == "50"
    assert params["max_days_old"] == "7"
    assert params["sort_by"] == "date"
    assert params["content-type"] == "application/json"

    result = report.results["adzuna"]
    assert (result.fetched, result.calls, result.errors) == (2, 1, [])
    # Search results are not a full listing, so nothing can count as missed.
    assert result.checked == set()
    # The HTTP library logs each request URL; the credentials are masked there too.
    assert "HTTP Request" in caplog.text
    assert FAKE_KEY not in caplog.text
    assert "app_key=REDACTED" in caplog.text


async def test_failed_call_is_not_retried_and_hides_the_key(
    adzuna_on: None, sample: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    import jobops.sources.adzuna as adzuna_module

    monkeypatch.setattr(adzuna_module, "API", "https://down.adzuna.test/v1/api/jobs/in/search/1")
    seen: list[httpx.Request] = []
    async with PoliteClient(
        user_agent="jobops-test",
        max_attempts=4,
        rate_overrides={"adzuna": 1000},
        transport=httpx.MockTransport(_handler(seen, sample)),
        backoff=lambda _s: 0,
    ) as client:
        report = await collect_all(client, [(AdzunaAdapter(), [SEARCH])])

    assert len(seen) == 1  # every call is billed: no retries
    result = report.results["adzuna"]
    assert result.calls == 1
    assert len(result.errors) == 1
    assert FAKE_KEY not in result.errors[0]
    assert FAKE_ID not in result.errors[0]


# --- database: stored URLs, call budget and the run ------------------------------------


def _profile(slug: str, roles: list[str], cities: list[str]) -> Profile:
    return Profile(
        user_id=1,
        slug=slug,
        name=slug,
        target_roles=roles,
        experience_min=0,
        experience_max=3,
        locations=[{"city": c, "work_modes": ["onsite"]} for c in cities],
        weights={"role_fit": 30, "skills": 30, "experience": 20, "location": 15, "freshness": 5},
        source_file=f"profiles/{slug}.yaml",
        content_sha256="0" * 64,
    )


@pytest.fixture
def clean(engine: Engine) -> Iterator[Engine]:
    with Session(engine) as s:
        s.execute(delete(Run))
        s.execute(delete(Profile))
        s.commit()
    yield engine
    with Session(engine) as s:
        s.execute(delete(Run))
        s.execute(delete(Profile))
        s.commit()


def _past_run(engine: Engine, started: datetime, calls: int) -> None:
    with Session(engine) as s:
        s.add(
            Run(
                started_at=started,
                status="succeeded",
                trigger="manual",
                counts={"adzuna": {"fetched": 0, "calls": calls}, "lever": {"calls": 99}},
            )
        )
        s.commit()


async def test_stored_url_hides_the_key(
    clean: Engine, adzuna_on: None, sample: dict[str, Any]
) -> None:
    run_id = start_run(clean, trigger="manual")
    async with PoliteClient(
        user_agent="jobops-test",
        rate_overrides={"adzuna": 1000},
        transport=httpx.MockTransport(_handler([], sample)),
        on_response=RawFetchRecorder(clean, run_id),
    ) as client:
        await collect_all(client, [(AdzunaAdapter(), [SEARCH])])

    (row,) = raw_fetches_for(clean, run_id, "adzuna")
    assert FAKE_KEY not in row.url
    assert FAKE_ID not in row.url
    assert "app_key=REDACTED" in row.url
    assert "what=DevOps+Engineer" in row.url


def test_calls_left_uses_the_tighter_of_day_and_month(
    clean: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
    _set(monkeypatch, JOBOPS_ADZUNA_DAILY_CALLS="10", JOBOPS_ADZUNA_MONTHLY_CALLS="30")
    try:
        assert calls_left(clean, now) == 10
        _past_run(clean, datetime(2026, 12, 13, 2, 0, tzinfo=UTC), 4)  # today
        assert calls_left(clean, now) == 6
        _past_run(clean, datetime(2026, 12, 2, 2, 0, tzinfo=UTC), 22)  # this month
        assert calls_left(clean, now) == 4
        _past_run(clean, datetime(2026, 11, 30, 2, 0, tzinfo=UTC), 500)  # last month
        assert calls_left(clean, now) == 4
        _past_run(clean, datetime(2026, 12, 13, 3, 0, tzinfo=UTC), 50)  # over budget
        assert calls_left(clean, now) == 0
    finally:
        get_settings.cache_clear()


def test_targets_come_from_profiles_and_stop_at_the_budget(
    clean: Engine, adzuna_on: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    with Session(clean) as s:
        s.add(_profile("p1", ["SRE", "Data Engineer"], ["Hyderabad", "Bengaluru"]))
        s.commit()
    assert len(AdzunaAdapter().targets(clean)) == 4

    _set(monkeypatch, JOBOPS_ADZUNA_DAILY_CALLS="3")
    got = AdzunaAdapter().targets(clean)
    assert [(t.what, t.where) for t in got] == [
        ("SRE", "Hyderabad"),
        ("Data Engineer", "Hyderabad"),
        ("SRE", "Bengaluru"),
    ]


async def test_run_skips_adzuna_when_off_and_refuses_it_by_name(
    clean: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _set(monkeypatch, JOBOPS_ADZUNA_ENABLED="false")
    try:
        with pytest.raises(ValueError, match="switched off"):
            await run_pipeline(clean, ["adzuna"])
    finally:
        get_settings.cache_clear()


async def test_run_records_calls_for_the_budget(
    clean: Engine, adzuna_on: None, sample: dict[str, Any]
) -> None:
    with Session(clean) as s:
        s.add(_profile("p1", ["DevOps Engineer"], ["Hyderabad", "Bengaluru"]))
        s.commit()
    client = PoliteClient(
        user_agent="jobops-test",
        rate_overrides={"adzuna": 1000},
        transport=httpx.MockTransport(_handler([], sample)),
    )
    run_id, report = await run_pipeline(clean, ["adzuna"], client=client)

    assert report.results["adzuna"].calls == 2
    with Session(clean) as s:
        assert s.get_one(Run, run_id).counts["adzuna"]["calls"] == 2
    assert calls_left(clean) == get_settings().jobops_adzuna_daily_calls - 2
