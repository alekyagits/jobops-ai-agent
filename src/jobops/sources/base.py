"""Source adapter interface and the per-run fan-out across sources (R2.1, R2.3).

An adapter knows one job source (Greenhouse, Lever, ...): which URLs to call and how to
turn a response into ``SourcePosting`` items. It never builds its own HTTP client;
it gets the shared ``PoliteClient``, so rate limits, robots rules, retries and raw
storage apply to every source the same way.

Each adapter's class docstring MUST list the exact endpoint paths it calls, under an
``Endpoints:`` heading (checked by tests).
"""

from __future__ import annotations

import asyncio
import logging
import time
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import Iterable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, ClassVar

from opentelemetry import metrics, trace

from jobops.posting_trace import Stage
from jobops.sources.http import FetchError, PoliteClient

if TYPE_CHECKING:
    from sqlalchemy import Engine
from jobops.telemetry import log_context

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)
contract_failures = metrics.get_meter(__name__).create_counter(
    "jobops.source.contract_failures",
    description="Responses that no longer match the shape the adapter relies on",
)


class ContractError(ValueError):
    """The source answered, but its response changed shape, so the parser needs a fix.

    Unlike a failed request this does not go away by itself. ``collect_source`` raises an
    alert (see docs/runbooks/source-contract.md) and carries on with the next company.
    """


@dataclass(frozen=True)
class CompanyTarget:
    """One unit of work for an adapter: a watchlisted company's board, or for a search
    source (Adzuna) one keyword search, with ``what`` and ``where`` set."""

    name: str
    board_slug: str
    company_id: int | None = None
    what: str | None = None
    where: str | None = None
    #: For a search: the region it is in (``jobops.regions``)
    region: str | None = None
    #: The regions a watchlisted company is read for; empty: all (``jobops.regions``)
    regions: tuple[str, ...] = ()


@dataclass(frozen=True)
class SourcePosting:
    """One posting as the source gave it, lightly typed. Normalizing is M2's job."""

    source: str
    external_id: str
    title: str
    company: str
    url: str
    locations: tuple[str, ...] = ()
    posted_at: datetime | None = None
    updated_at: datetime | None = None
    departments: tuple[str, ...] = ()
    #: The source's own onsite/hybrid/remote flag, lower-cased, when it has one.
    workplace_type: str | None = None
    #: The source's own experience field, when it has one ("2-4 years").
    experience: str | None = None
    description_html: str | None = field(default=None, compare=False, repr=False)
    raw: dict[str, Any] = field(default_factory=dict[str, Any], compare=False, repr=False)


class SourceAdapter(ABC):
    """Base class for one job source. Subclasses set ``name`` and implement ``fetch``."""

    name: ClassVar[str]
    #: Default requests per second; override with JOBOPS_SOURCE_RATE_LIMITS.
    default_rate_per_second: ClassVar[float] = 1.0
    #: False only for an official API that issued us a key for this use (see http.py).
    obeys_robots: ClassVar[bool] = True
    #: Lower the client's attempts per request, for sources that bill every call.
    max_attempts: ClassVar[int | None] = None
    #: True when one successful fetch lists everything the company has open, so a
    #: posting missing from it may be gone (JOB-33). False for search results.
    full_listing: ClassVar[bool] = True

    def gone(self) -> set[str]:
        """After the run's fetches: the stored jobs, by external id, that the source itself said
        are not open any more. For boards of many companies, which ``full_listing`` cannot do."""
        return set()

    @classmethod
    def enabled(cls) -> bool:
        """Whether a run with no sources named includes this one."""
        return True

    def targets(self, engine: Engine) -> list[CompanyTarget]:
        """This run's work: by default the enabled watchlist companies on this ATS."""
        from jobops.watchlist import targets  # local: watchlist imports sources

        return targets(engine, self.name)

    @abstractmethod
    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        """Return the company's current postings. Raise on failure; never swallow."""

    def replays(self, url: str) -> bool:
        """Whether a stored response from this URL is one ``parse`` reads."""
        return True

    def parse(self, company: CompanyTarget, data: Any) -> list[SourcePosting]:
        """Turn one stored response body into postings, for replaying a run.

        Raise ``ValueError`` when the body is not in the source's shape.
        """
        raise NotImplementedError(f"{self.name} cannot replay stored responses")


#: The company an adapter is fetching right now, so the raw-storage hook can tag each
#: response with it. Set by ``collect_source``; each asyncio task (one per source) sees
#: only its own value.
current_company: ContextVar[CompanyTarget | None] = ContextVar("current_company", default=None)


@dataclass
class SourceResult:
    """Outcome of one source in one run."""

    source: str
    postings: list[SourcePosting] = field(default_factory=list[SourcePosting])
    fetched: int = 0
    errors: list[str] = field(default_factory=list[str])
    #: How many of the errors are an answer that changed shape (JOB-56).
    changed: int = 0
    #: Companies whose board answered in full this run. Only their postings can count
    #: as missing; a company whose fetch failed tells us nothing (JOB-33).
    checked: set[str] = field(default_factory=set[str])
    #: External ids the source said are not open any more (``SourceAdapter.gone``).
    gone: set[str] = field(default_factory=set[str])
    #: Postings this source added to ``posting`` for the first time (set by dedupe).
    new: int = 0
    #: Postings closed this run that were listed on this source (set by the lifecycle).
    closed: int = 0
    #: Postings dropped because none of their locations is in the target area (JOB-60).
    outside: int = 0
    #: Requests sent this run, retries included (the Adzuna call budget counts these).
    calls: int = 0
    #: ``fetched`` and ``new`` by region, for the metrics (JOB-114).
    fetched_in: Counter[str] = field(default_factory=Counter[str])
    new_in: Counter[str] = field(default_factory=Counter[str])
    #: When each posting was fetched, by external id (for its trace).
    fetches: dict[str, Stage] = field(default_factory=dict[str, Stage])

    @property
    def counts(self) -> dict[str, int]:
        """Shape stored in ``run.counts[source]``."""
        return {
            "fetched": self.fetched,
            "outside": self.outside,
            "new": self.new,
            "closed": self.closed,
            "errors": len(self.errors),
            "changed": self.changed,
            "calls": self.calls,
        }


@dataclass
class RunReport:
    results: dict[str, SourceResult]

    @property
    def counts(self) -> dict[str, dict[str, int]]:
        return {name: r.counts for name, r in self.results.items()}

    @property
    def status(self) -> str:
        """Run status: failed only if every source failed outright."""
        if not self.results:
            return "succeeded"
        failed = [r for r in self.results.values() if r.errors and not r.fetched]
        if len(failed) == len(self.results):
            return "failed"
        if any(r.errors for r in self.results.values()):
            return "partial"
        return "succeeded"


async def collect_source(
    adapter: SourceAdapter, client: PoliteClient, companies: Iterable[CompanyTarget]
) -> SourceResult:
    """Fetch every company for one source. A failing company is recorded and skipped."""
    client.configure_source(
        adapter.name,
        adapter.default_rate_per_second,
        robots=adapter.obeys_robots,
        max_attempts=adapter.max_attempts,
    )
    result = SourceResult(source=adapter.name)
    calls_before = client.calls[adapter.name]
    with tracer.start_as_current_span(f"source {adapter.name}") as span:
        for company in companies:
            current_company.set(company)
            started = time.time_ns()
            try:
                with log_context(source=adapter.name, company=company.name):
                    postings = await adapter.fetch(client, company)
            except FetchError as exc:
                msg = f"{company.name}: {exc}"
                log.warning("source %s failed for %s", adapter.name, msg)
                result.errors.append(msg)
                continue
            except ContractError as exc:
                msg = f"{company.name}: contract failure: {exc}"
                log.error(
                    "ALERT source contract: %s changed shape for %s",
                    adapter.name,
                    msg,
                    extra={
                        "alert": "source_contract",
                        "source": adapter.name,
                        "company": company.name,
                    },
                )
                result.changed += 1
                contract_failures.add(1, {"source": adapter.name})
                span.add_event("contract failure", {"company": company.name, "error": str(exc)})
                result.errors.append(msg)
                continue
            except Exception as exc:  # an adapter bug must not stop the other sources
                msg = f"{company.name}: unexpected {type(exc).__name__}: {exc}"
                log.exception("source %s crashed for %s", adapter.name, company.name)
                result.errors.append(msg)
                continue
            result.postings.extend(postings)
            result.fetched += len(postings)
            fetch = Stage("fetch", started, time.time_ns())
            result.fetches.update((p.external_id, fetch) for p in postings)
            if adapter.full_listing:
                result.checked.add(company.name)
        current_company.set(None)
        result.gone = adapter.gone()
        result.calls = client.calls[adapter.name] - calls_before
        span.set_attribute("jobops.source", adapter.name)
        span.set_attribute("jobops.fetched", result.fetched)
        span.set_attribute("jobops.errors", len(result.errors))
    return result


async def collect_all(
    client: PoliteClient,
    work: Sequence[tuple[SourceAdapter, Sequence[CompanyTarget]]],
) -> RunReport:
    """Run all sources concurrently (each still sequential and rate-limited inside).

    One source failing, even with an unexpected crash, never fails the others.
    """
    outcomes = await asyncio.gather(
        *(collect_source(adapter, client, companies) for adapter, companies in work),
        return_exceptions=True,
    )
    results: dict[str, SourceResult] = {}
    for (adapter, _companies), outcome in zip(work, outcomes, strict=True):
        if isinstance(outcome, BaseException):
            if not isinstance(outcome, Exception):
                raise outcome  # KeyboardInterrupt, CancelledError: let them through
            results[adapter.name] = SourceResult(
                source=adapter.name, errors=[f"source crashed: {outcome!r}"]
            )
        else:
            results[adapter.name] = outcome
    return RunReport(results)
