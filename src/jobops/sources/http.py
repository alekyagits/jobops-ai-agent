"""Polite HTTP client shared by every source adapter (R2.3, R2.4).

What "polite" means here:

- Every request carries an identifying User-Agent (``JOBOPS_USER_AGENT``).
- Each source has its own rate limit: a minimum gap between its requests.
- robots.txt is checked per site before the first request and cached; a disallowed
  path is never fetched. Rules follow RFC 9309: the most specific match wins
  (``jobops.sources.robots``). A robots.txt answered with 429 or 5xx, or unreachable,
  blocks the whole site for the run. The one exception is an official API that issued us
  a key for exactly this use (Adzuna): robots.txt is aimed at crawlers, and such a source
  is set up with ``robots=False``. Its rate limit and call budget still apply.
- Transient failures (network errors, timeouts, 429 and 5xx) are retried with
  exponential backoff and jitter, honouring ``Retry-After`` up to a cap. Other 4xx
  responses are not retried.

Every final response, success or error, is passed to ``on_response`` so the raw body
can be stored before any parsing (JOB-18). Credentials sent as query parameters are
masked with ``redact_url`` wherever a URL is stored, logged or put in an error.
"""

from __future__ import annotations

import asyncio
import email.utils
import logging
import time
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, cast

import httpx2 as httpx
from tenacity import (
    AsyncRetrying,
    RetryCallState,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

from jobops.settings import get_settings
from jobops.sources.robots import RobotsRules

log = logging.getLogger(__name__)

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER_S = 120.0
#: Query parameters that carry credentials; their values never leave the request.
SECRET_PARAMS = frozenset({"app_id", "app_key", "api_key", "key", "token", "access_token"})


def redact_url(url: str | httpx.URL) -> str:
    """The URL with the values of credential query parameters replaced by ``REDACTED``."""
    parsed = httpx.URL(str(url))
    if not any(name.lower() in SECRET_PARAMS for name in parsed.params):
        return str(parsed)
    params = [
        (name, "REDACTED" if name.lower() in SECRET_PARAMS else value)
        for name, value in parsed.params.multi_items()
    ]
    return str(parsed.copy_with(params=params))


class _RedactUrls(logging.Filter):
    """Masks credentials in the URLs the HTTP library logs for every request."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and any(isinstance(a, httpx.URL) for a in record.args):
            record.args = tuple(
                redact_url(a) if isinstance(a, httpx.URL) else a for a in record.args
            )
        return True


logging.getLogger(httpx.__name__).addFilter(_RedactUrls())


class FetchError(Exception):
    """A request that failed for good: retries used up, or not worth retrying."""

    def __init__(
        self,
        message: str,
        *,
        url: str,
        status_code: int | None = None,
        response: httpx.Response | None = None,
    ) -> None:
        super().__init__(message)
        self.url = url
        self.status_code = status_code
        self.response = response  # of a 4xx: an error page can say why


class RetryableStatus(FetchError):
    """429 or 5xx: worth another try. Carries Retry-After when the server sent one."""

    def __init__(self, response: httpx.Response) -> None:
        url = redact_url(response.request.url)
        super().__init__(
            f"HTTP {response.status_code} from {url}",
            url=url,
            status_code=response.status_code,
        )
        self.response = response
        self.retry_after = parse_retry_after(response.headers.get("Retry-After"))


class RobotsDisallowed(FetchError):
    """robots.txt does not allow our User-Agent to fetch this URL."""


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """Seconds to wait from a Retry-After header (delta-seconds or HTTP date)."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    return max(0.0, (when - (now or datetime.now(UTC))).total_seconds())


class RateLimiter:
    """Minimum gap between calls, shared by all tasks of one source."""

    def __init__(
        self,
        per_second: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if per_second <= 0:
            raise ValueError("rate limit must be > 0 requests per second")
        self.interval = 1.0 / per_second
        self._clock = clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._next_at = 0.0

    async def wait(self) -> None:
        async with self._lock:
            now = self._clock()
            if now < self._next_at:
                await self._sleep(self._next_at - now)
                now = self._next_at
            self._next_at = now + self.interval


class _WaitWithRetryAfter:
    """Exponential backoff with jitter, unless the server said how long to wait."""

    def __init__(self, base: Callable[[RetryCallState], float]) -> None:
        self._base = base

    def __call__(self, state: RetryCallState) -> float:
        exc = state.outcome.exception() if state.outcome else None
        if isinstance(exc, RetryableStatus) and exc.retry_after is not None:
            return min(exc.retry_after, MAX_RETRY_AFTER_S)
        return self._base(state)


def _is_retryable(exc: BaseException) -> bool:
    return isinstance(exc, RetryableStatus | httpx.TransportError)


ResponseHook = Callable[[str, httpx.Response], Awaitable[None]]


@dataclass
class PoliteClient:
    """One shared client per run. Use as ``async with PoliteClient() as client``."""

    user_agent: str = field(default_factory=lambda: get_settings().jobops_user_agent)
    max_attempts: int = field(default_factory=lambda: get_settings().jobops_http_max_attempts)
    timeout_s: float = field(default_factory=lambda: get_settings().jobops_http_timeout_s)
    rate_overrides: dict[str, float] = field(
        default_factory=lambda: dict(get_settings().jobops_source_rate_limits)
    )
    on_response: ResponseHook | None = None
    transport: httpx.AsyncBaseTransport | None = None
    #: Also check robots.txt for each address a request is redirected to. For links a
    #: person gives us, which can lead to any site.
    robots_on_redirects: bool = False
    backoff: Callable[[RetryCallState], float] = field(
        default_factory=lambda: wait_exponential_jitter(initial=1, max=30, jitter=1)
    )
    _http: httpx.AsyncClient | None = field(default=None, init=False, repr=False)
    _limiters: dict[str, RateLimiter] = field(
        default_factory=dict[str, RateLimiter], init=False, repr=False
    )
    _robots: dict[str, RobotsRules] = field(
        default_factory=dict[str, RobotsRules], init=False, repr=False
    )
    _robots_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)
    _no_robots: set[str] = field(default_factory=set[str], init=False, repr=False)
    _attempts: dict[str, int] = field(default_factory=dict[str, int], init=False, repr=False)
    #: Requests that reached the server, per source, retries included: what a metered
    #: API bills. robots.txt fetches are not counted.
    calls: Counter[str] = field(default_factory=Counter[str], init=False)

    async def __aenter__(self) -> PoliteClient:
        self._http = httpx.AsyncClient(
            headers={"User-Agent": self.user_agent},
            timeout=self.timeout_s,
            follow_redirects=True,
            transport=self.transport,
            event_hooks={"request": [self._check_hop]} if self.robots_on_redirects else {},
        )
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    @property
    def http(self) -> httpx.AsyncClient:
        if self._http is None:
            raise RuntimeError("use PoliteClient inside 'async with'")
        return self._http

    def configure_source(
        self,
        source: str,
        default_per_second: float,
        *,
        robots: bool = True,
        max_attempts: int | None = None,
    ) -> None:
        """Set a source's rate limit: env override first, else the adapter default.

        ``robots=False`` is only for an official API we hold a key for (see the module
        docstring). ``max_attempts`` caps retries for a source whose every call is
        billed; it can only lower the client-wide setting.
        """
        if source not in self._limiters:
            rate = self.rate_overrides.get(source, default_per_second)
            self._limiters[source] = RateLimiter(rate)
            if not robots:
                self._no_robots.add(source)
            if max_attempts is not None:
                self._attempts[source] = max(1, min(max_attempts, self.max_attempts))

    def attempts_for(self, source: str) -> int:
        return self._attempts.get(source, self.max_attempts)

    def rate_for(self, source: str) -> float:
        return 1.0 / self._limiters[source].interval

    async def get(self, source: str, url: str, **params: Any) -> httpx.Response:
        """GET with robots check, rate limit and retries. Returns a 2xx response.

        Raises FetchError (or a subclass) when the request fails for good.
        """
        if source not in self._limiters:
            raise RuntimeError(f"call configure_source({source!r}, ...) first")
        if source not in self._no_robots and not await self._allowed(url):
            raise RobotsDisallowed(f"robots.txt disallows {url}", url=url)

        attempts = self.attempts_for(source)
        retrying = AsyncRetrying(
            stop=stop_after_attempt(attempts),
            wait=_WaitWithRetryAfter(self.backoff),
            retry=retry_if_exception(_is_retryable),
            before_sleep=lambda s: log.warning(
                "retrying %s %s after attempt %d: %s",
                source,
                url,
                s.attempt_number,
                s.outcome.exception() if s.outcome else None,
            ),
            reraise=True,
        )
        try:
            response = cast(httpx.Response, await retrying(self._attempt, source, url, params))
        except RetryableStatus as exc:
            await self._report(source, exc.response)
            raise FetchError(
                f"{source}: gave up after {attempts} attempts: {exc}",
                url=url,
                status_code=exc.status_code,
            ) from exc
        except httpx.TransportError as exc:
            raise FetchError(
                f"{source}: gave up after {attempts} attempts: {exc!r}", url=url
            ) from exc

        await self._report(source, response)
        if response.is_error:
            raise FetchError(
                f"{source}: HTTP {response.status_code} from {url}",
                url=url,
                status_code=response.status_code,
                response=response,
            )
        return response

    async def _attempt(self, source: str, url: str, params: dict[str, Any]) -> httpx.Response:
        """One rate-limited try; 429/5xx become RetryableStatus so tenacity retries them."""
        await self._limiters[source].wait()
        response = await self.http.get(url, params=params or None)
        self.calls[source] += 1
        if response.status_code in RETRYABLE_STATUS:
            raise RetryableStatus(response)
        return response

    async def _report(self, source: str, response: httpx.Response) -> None:
        if self.on_response is not None:
            await self.on_response(source, response)

    async def _check_hop(self, request: httpx.Request) -> None:
        """Runs before every request, redirects included. Repeats use the cached rules."""
        url = str(request.url)
        if request.url.path != "/robots.txt" and not await self._allowed(url):
            raise RobotsDisallowed(f"robots.txt disallows {redact_url(url)}", url=redact_url(url))

    async def _allowed(self, url: str) -> bool:
        parsed = httpx.URL(url)
        origin = f"{parsed.scheme}://{parsed.netloc.decode()}"
        async with self._robots_lock:
            parser = self._robots.get(origin)
            if parser is None:
                parser = await self._load_robots(origin)
                self._robots[origin] = parser
        return parser.can_fetch(self.user_agent, url)

    async def _load_robots(self, origin: str) -> RobotsRules:
        """Fetch and parse robots.txt, following RFC 9309 for errors:
        4xx means no rules (allow all); 5xx or unreachable means disallow all.

        429 is the exception: the site is rate limiting us or showing a bot challenge,
        so it counts as unreachable, as major crawlers treat it. The result is cached
        for this client only, so the next run asks again. Rules are matched the RFC 9309
        way (``jobops.sources.robots``): the most specific rule wins."""
        try:
            response = await self.http.get(origin + "/robots.txt")
        except httpx.TransportError as exc:
            log.warning("robots.txt unreachable for %s, treating as disallow all: %r", origin, exc)
            return RobotsRules.disallow_all()
        if response.status_code >= 500 or response.status_code == 429:
            log.warning("robots.txt HTTP %d for %s, disallow all", response.status_code, origin)
            return RobotsRules.disallow_all()
        if response.status_code >= 400:
            return RobotsRules.allow_all()  # no rules: everything allowed
        return RobotsRules.parse(response.text)
