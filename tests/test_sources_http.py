"""PoliteClient: User-Agent, robots, retries with backoff, rate limits, response hook."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

import httpx2 as httpx
import pytest

from jobops.sources.http import (
    FetchError,
    PoliteClient,
    RateLimiter,
    RobotsDisallowed,
    parse_retry_after,
)

pytestmark = pytest.mark.anyio

Handler = Callable[[httpx.Request], httpx.Response]
ROBOTS_OK = "User-agent: *\nDisallow: /private/\n"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def make_client(handler: Handler, **kwargs: object) -> PoliteClient:
    client = PoliteClient(
        user_agent="jobops-test/1.0 (+https://example.com)",
        max_attempts=3,
        timeout_s=5,
        rate_overrides={},
        transport=httpx.MockTransport(handler),
        backoff=lambda _state: 0,  # no real sleeping in tests
        **kwargs,  # pyright: ignore[reportArgumentType]
    )
    client.configure_source("demo", 1000)
    return client


def routes(api: Handler, robots: httpx.Response | None = None) -> tuple[Handler, list[str]]:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/robots.txt":
            return robots or httpx.Response(200, text=ROBOTS_OK)
        return api(request)

    return handler, seen


async def test_sends_user_agent_and_returns_response() -> None:
    agents: list[str] = []

    def api(request: httpx.Request) -> httpx.Response:
        agents.append(request.headers["User-Agent"])
        return httpx.Response(200, json={"jobs": []})

    handler, _ = routes(api)
    async with make_client(handler) as client:
        resp = await client.get("demo", "https://boards.example.com/jobs")
    assert resp.json() == {"jobs": []}
    assert agents == ["jobops-test/1.0 (+https://example.com)"]


async def test_retries_5xx_then_succeeds() -> None:
    calls = iter([503, 502, 200])
    handler, seen = routes(lambda _r: httpx.Response(next(calls), text="x"))
    async with make_client(handler) as client:
        resp = await client.get("demo", "https://boards.example.com/jobs")
    assert resp.status_code == 200
    assert seen.count("/jobs") == 3


async def test_gives_up_after_max_attempts_and_reports_last_response() -> None:
    reported: list[tuple[str, int]] = []

    async def hook(source: str, response: httpx.Response) -> None:
        reported.append((source, response.status_code))

    handler, seen = routes(lambda _r: httpx.Response(503, text="down"))
    async with make_client(handler, on_response=hook) as client:
        with pytest.raises(FetchError) as info:
            await client.get("demo", "https://boards.example.com/jobs")
    assert info.value.status_code == 503
    assert seen.count("/jobs") == 3
    assert reported == [("demo", 503)]


async def test_transport_errors_are_retried() -> None:
    attempts = {"n": 0}

    def api(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise httpx.ConnectError("boom", request=request)
        return httpx.Response(200, text="ok")

    handler, _ = routes(api)
    async with make_client(handler) as client:
        assert (await client.get("demo", "https://boards.example.com/jobs")).text == "ok"


async def test_404_is_not_retried_but_is_reported() -> None:
    reported: list[int] = []

    async def hook(_source: str, response: httpx.Response) -> None:
        reported.append(response.status_code)

    handler, seen = routes(lambda _r: httpx.Response(404, text="nope"))
    async with make_client(handler, on_response=hook) as client:
        with pytest.raises(FetchError) as info:
            await client.get("demo", "https://boards.example.com/jobs")
    assert info.value.status_code == 404
    assert seen.count("/jobs") == 1
    assert reported == [404]


async def test_robots_disallow_blocks_request() -> None:
    handler, seen = routes(lambda _r: httpx.Response(200))
    async with make_client(handler) as client:
        with pytest.raises(RobotsDisallowed):
            await client.get("demo", "https://boards.example.com/private/x")
    assert "/private/x" not in seen


async def test_robots_most_specific_rule_wins() -> None:
    careers_only = httpx.Response(200, text="User-agent: *\nDisallow: /\nAllow: /careers/\n")
    handler, seen = routes(lambda _r: httpx.Response(200), robots=careers_only)
    async with make_client(handler) as client:
        await client.get("demo", "https://boards.example.com/careers/api/jobs")
        with pytest.raises(RobotsDisallowed):
            await client.get("demo", "https://boards.example.com/ats/page")
    assert seen == ["/robots.txt", "/careers/api/jobs"]


async def test_robots_fetched_once_per_site() -> None:
    handler, seen = routes(lambda _r: httpx.Response(200))
    async with make_client(handler) as client:
        await client.get("demo", "https://boards.example.com/a")
        await client.get("demo", "https://boards.example.com/b")
    assert seen.count("/robots.txt") == 1


@pytest.mark.parametrize(
    ("robots", "allowed"),
    [
        (httpx.Response(404), True),  # no robots.txt: no rules
        (httpx.Response(401), True),  # RFC 9309: 4xx means unavailable, allow
        (httpx.Response(403), True),
        (httpx.Response(500), False),  # RFC 9309: 5xx means unreachable, disallow
        (httpx.Response(503), False),
        # Rate limited or bot challenge: treated as unreachable, never as "no rules".
        (httpx.Response(429, headers={"cf-mitigated": "challenge"}, text="<html>"), False),
    ],
)
async def test_robots_error_handling(robots: httpx.Response, allowed: bool) -> None:
    handler, seen = routes(lambda _r: httpx.Response(200), robots=robots)
    async with make_client(handler) as client:
        if allowed:
            await client.get("demo", "https://boards.example.com/jobs")
        else:
            with pytest.raises(RobotsDisallowed):
                await client.get("demo", "https://boards.example.com/jobs")
    assert ("/jobs" in seen) is allowed


async def test_robots_429_blocks_the_site_for_the_run_only() -> None:
    answers = iter([httpx.Response(429), httpx.Response(200, text=ROBOTS_OK)])
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return next(answers) if request.url.path == "/robots.txt" else httpx.Response(200)

    async with make_client(handler) as client:
        for path in ("/a", "/b"):
            with pytest.raises(RobotsDisallowed):
                await client.get("demo", f"https://boards.example.com{path}")
    async with make_client(handler) as client:  # next run asks again
        await client.get("demo", "https://boards.example.com/a")
    assert seen == ["/robots.txt", "/robots.txt", "/a"]


async def test_retry_after_header_is_used_for_the_wait() -> None:
    waits: list[float] = []
    calls = iter([429, 200])

    def api(_r: httpx.Request) -> httpx.Response:
        code = next(calls)
        return httpx.Response(code, headers={"Retry-After": "0"} if code == 429 else {})

    handler, _ = routes(api)
    client = make_client(handler)

    def backoff(_state: object) -> float:
        waits.append(99)
        return 0

    client.backoff = backoff  # pyright: ignore[reportAttributeAccessIssue]
    async with client:
        assert (await client.get("demo", "https://boards.example.com/jobs")).status_code == 200
    assert waits == []  # Retry-After won over the exponential backoff


def test_parse_retry_after() -> None:
    now = datetime(2026, 12, 8, 10, 0, 0, tzinfo=UTC)
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after("Tue, 08 Dec 2026 10:00:30 GMT", now=now) == 30.0
    assert parse_retry_after("garbage") is None
    assert parse_retry_after(None) is None


async def test_rate_limiter_spaces_calls() -> None:
    clock = {"t": 0.0}
    slept: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        clock["t"] += seconds

    limiter = RateLimiter(2, clock=lambda: clock["t"], sleep=fake_sleep)
    for _ in range(3):
        await limiter.wait()
    assert slept == [0.5, 0.5]


def test_rate_limit_override_from_settings() -> None:
    client = PoliteClient(rate_overrides={"greenhouse": 5})
    client.configure_source("greenhouse", 1)
    client.configure_source("lever", 0.5)
    assert client.rate_for("greenhouse") == 5
    assert client.rate_for("lever") == 0.5


def test_rate_limit_must_be_positive() -> None:
    with pytest.raises(ValueError, match="> 0"):
        RateLimiter(0)


def test_redact_url_hides_credentials_only() -> None:
    from jobops.sources.http import redact_url

    url = "https://api.example.com/search/1?app_id=abc&what=SRE&app_key=s3cret&where=Pune"
    assert redact_url(url) == (
        "https://api.example.com/search/1?app_id=REDACTED&what=SRE&app_key=REDACTED&where=Pune"
    )
    plain = "https://boards.example.com/v1/jobs?content=true"
    assert redact_url(plain) == plain
