"""Run bookkeeping, raw response storage (R2.2) and the hand-off to postings (R3).

Every response the PoliteClient gets, success or error, is written to ``raw_fetch``
*before* the adapter parses it. A parser that crashes later cannot lose the payload,
and a fixed parser can be replayed against past runs with ``raw_fetches_for``.

After fetching, each run normalizes what it found, keeps the postings in the target area
(``jobops.postings.area``) and upserts them into ``posting`` and ``posting_source``
(``jobops.postings.dedupe``), so ``run.counts`` shows how many postings were outside the
area and how many were new. New and changed postings are then pre-scored for every
profile (``jobops.scoring``).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx2 as httpx
from opentelemetry import trace
from sqlalchemy import Connection, Engine, func, select, update
from sqlalchemy.orm import Session

from jobops.db.models import RawFetch, Run
from jobops.sources import ADAPTERS, PoliteClient, collect_all
from jobops.sources.base import CompanyTarget, RunReport, SourceAdapter, current_company
from jobops.sources.http import redact_url

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

#: Namespace of the advisory locks that show a run is alive ("JOB" in ASCII).
RUN_LOCK = 0x4A4F42


def start_run(engine: Engine, trigger: str = "scheduled", alive: Connection | None = None) -> int:
    """Insert a ``run`` row with status running and return its id.

    ``alive`` then holds a lock for the run until it is closed. Postgres also releases it
    when the process dies, which is how ``fail_interrupted_runs`` tells the two apart. The
    lock is taken before the row is committed, so nobody sees the run without it."""
    with Session(engine) as s:
        run = Run(trigger=trigger)
        s.add(run)
        s.flush()
        if alive is not None:
            alive.execute(select(func.pg_advisory_lock(RUN_LOCK, run.id)))
            alive.commit()
        s.commit()
        return run.id


def fail_interrupted_runs(engine: Engine) -> list[int]:
    """Mark runs failed that say running but whose process is gone. Returns their ids."""
    failed: list[int] = []
    with Session(engine) as s:
        for run_id in s.scalars(select(Run.id).where(Run.status == "running")).all():
            if not s.scalar(select(func.pg_try_advisory_xact_lock(RUN_LOCK, run_id))):
                continue  # still going
            ended = s.scalar(
                update(Run)
                .where(Run.id == run_id, Run.status == "running")  # it may just have finished
                .values(status="failed", finished_at=datetime.now(UTC))
                .returning(Run.id)
            )
            if ended is not None:
                failed.append(ended)
        s.commit()
    return failed


def finish_run(engine: Engine, run_id: int, report: RunReport, status: str | None = None) -> None:
    """Store the run's final status, counts per source and end time."""
    with Session(engine) as s:
        run = s.get_one(Run, run_id)
        run.status = status or report.status
        run.counts = report.counts
        run.finished_at = datetime.now(UTC)
        s.commit()


@dataclass
class RawFetchRecorder:
    """``PoliteClient.on_response`` hook that saves each response to ``raw_fetch``.

    The DB write runs in a worker thread so the event loop keeps serving the other
    sources. If the write fails, the error propagates and that fetch counts as failed:
    a response we could not store is not one we should parse.
    """

    engine: Engine
    run_id: int

    async def __call__(self, source: str, response: httpx.Response) -> None:
        company = current_company.get()
        row = RawFetch(
            run_id=self.run_id,
            company_id=company.company_id if company else None,
            source=source,
            url=redact_url(response.url),
            status_code=response.status_code,
            content_type=response.headers.get("Content-Type"),
            body=response.text,
            body_sha256=hashlib.sha256(response.content).hexdigest(),
        )
        await asyncio.to_thread(self._save, row)

    def _save(self, row: RawFetch) -> None:
        with Session(self.engine) as s:
            s.add(row)
            s.commit()


def raw_fetches_for(engine: Engine, run_id: int, source: str | None = None) -> Sequence[RawFetch]:
    """Stored responses of one run, oldest first: the input for replaying a parser."""
    query = select(RawFetch).where(RawFetch.run_id == run_id).order_by(RawFetch.id)
    if source is not None:
        query = query.where(RawFetch.source == source)
    with Session(engine, expire_on_commit=False) as s:
        return s.scalars(query).all()


async def run_pipeline(
    engine: Engine,
    sources: Sequence[str] | None = None,
    trigger: str = "manual",
    client: PoliteClient | None = None,
) -> tuple[int, RunReport]:
    """One ingestion run: start a run row, fetch every enabled watchlist company for
    each source, store raw responses as they arrive, then record status and counts."""
    names = list(sources) if sources else [n for n, a in ADAPTERS.items() if a.enabled()]
    unknown = [n for n in names if n not in ADAPTERS]
    if unknown:
        raise ValueError(f"no adapter for {unknown}; known: {sorted(ADAPTERS)}")
    off = [n for n in names if not ADAPTERS[n].enabled()]
    if off:
        raise ValueError(f"{off} switched off; see the README to turn a source on")
    adapters = [ADAPTERS[n]() for n in names]
    work: list[tuple[SourceAdapter, Sequence[CompanyTarget]]] = [
        (a, a.targets(engine)) for a in adapters
    ]

    with engine.connect() as alive:
        alive.detach()  # from the pool, so closing it releases the run's lock
        run_id = start_run(engine, trigger, alive)
        report = await _run(engine, run_id, names, work, trigger, client)
    return run_id, report


async def _run(
    engine: Engine,
    run_id: int,
    names: Sequence[str],
    work: Sequence[tuple[SourceAdapter, Sequence[CompanyTarget]]],
    trigger: str,
    client: PoliteClient | None,
) -> RunReport:
    http = client or PoliteClient()
    http.on_response = RawFetchRecorder(engine, run_id)
    # One trace per run: the source spans from collect_all are children of this span.
    with tracer.start_as_current_span("ingest run") as span:
        span.set_attribute("jobops.run_id", run_id)
        span.set_attribute("jobops.trigger", trigger)
        span.set_attribute("jobops.sources", names)
        try:
            async with http:
                report = await collect_all(http, work)
            store_run_postings(engine, run_id, report)
        except BaseException:
            finish_run(engine, run_id, RunReport({}), status="failed")
            span.set_attribute("jobops.status", "failed")
            raise
        finish_run(engine, run_id, report)
        span.set_attribute("jobops.status", report.status)
        log.info(
            "run %d %s: %s",
            run_id,
            report.status,
            ", ".join(
                f"{k} {v['fetched']} fetched/{v['errors']} errors" for k, v in report.counts.items()
            ),
            extra={"run_id": run_id},
        )
    return report


def store_run_postings(engine: Engine, run_id: int, report: RunReport) -> None:
    """Keep the run's postings in the target area, upsert them, then close what is gone;
    record outside, new and closed counts."""
    from jobops.postings import from_source  # local: postings imports sources
    from jobops.postings.area import split_by_area, target_area
    from jobops.postings.dedupe import store_postings
    from jobops.postings.lifecycle import close_missing

    normalized = [from_source(p) for r in report.results.values() for p in r.postings]
    with tracer.start_as_current_span("store postings") as span:
        postings, outside = split_by_area(normalized, target_area())
        stored = store_postings(engine, postings, run_id)
        checked = {name: r.checked for name, r in report.results.items()}
        closed = close_missing(engine, run_id, checked)
        span.set_attribute("jobops.outside", sum(outside.values()))
        span.set_attribute("jobops.postings", stored.postings)
        span.set_attribute("jobops.new", stored.new)
        span.set_attribute("jobops.closed", sum(closed.values()))
    for name, result in report.results.items():
        result.outside = outside.get(name, 0)
        result.new = stored.new_by_source.get(name, 0)
        result.closed = closed.get(name, 0)
    score_after_run(engine, run_id)


def score_after_run(engine: Engine, run_id: int) -> None:
    """Pre-score what the run added or changed (JOB-38), then measure the ranking against
    the labelled eval set (JOB-39). The postings are already stored,
    so a scoring error is logged rather than failing the run; the next run retries it."""
    from jobops.evals import record_all  # local: both import postings
    from jobops.scoring.prescore import score_stale

    try:
        score_stale(engine)
        record_all(engine, run_id)  # precision@10 per profile with labels (JOB-39)
    except Exception:  # scoring must not lose a stored run
        log.exception("run %d: pre-scoring failed", run_id, extra={"run_id": run_id})


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m jobops.ingest", description="Run ingestion once")
    p.add_argument("sources", nargs="*", help=f"default: all switched on ({', '.join(ADAPTERS)})")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    from jobops.db import make_engine

    engine = make_engine()
    try:
        run_id, report = asyncio.run(run_pipeline(engine, a.sources, trigger="manual"))
    finally:
        engine.dispose()
    print(f"run {run_id}: {report.status}")
    for source, result in report.results.items():
        print(
            f"  {source}: {result.fetched} postings, {result.outside} outside the area, "
            f"{result.new} new, "
            f"{result.closed} closed, {len(result.errors)} errors"
        )
        for err in result.errors:
            print(f"    - {err}")


if __name__ == "__main__":
    main()
