"""Replay: re-parse stored raw responses with the current code (JOB-35).

Every response is saved in ``raw_fetch`` before it is parsed (R2.2). After a parser fix,
``replay_run`` reads a run's stored responses again, runs today's adapters and
normalizers on them, and upserts the result, without contacting any job board.

Replay only rewrites content. It does not count misses, close postings, reopen closed
ones or mark anything as seen now: an old run says nothing about what is live today.
That stays with real runs (``jobops.postings.lifecycle``). Running the same replay twice
changes nothing the second time.

After a region was switched on, ``--region`` finds its postings in the stored responses, so
they appear without waiting for the next run (JOB-114). Boards that were not asked while it was
off have no response yet; the next run brings those.

New and changed postings are pre-scored at once, because only scored ones are listed.

Raw responses are kept for ``JOBOPS_RETENTION_DAYS`` (JOB-34), so only recent runs can
be replayed. See docs/runbooks/replay.md.

    python -m jobops.replay                    # latest run
    python -m jobops.replay --run 9 --source lever
    python -m jobops.replay --region us        # only postings in one region
    python -m jobops.replay --dry-run          # parse only, write nothing
"""

from __future__ import annotations

import argparse
import json
import logging
from collections import Counter
from dataclasses import dataclass, field

from opentelemetry import trace
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from jobops.db.models import Company, RawFetch, Run
from jobops.ingest import raw_fetches_for
from jobops.postings import NormalizedPosting, from_source
from jobops.postings.area import region_area, split_by_area, target_area
from jobops.postings.dedupe import StoreReport, store_postings
from jobops.regions import REGIONS
from jobops.scoring.prescore import score_stale
from jobops.sources import ADAPTERS, CompanyTarget

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)


class NothingToReplay(LookupError):
    """The run has no stored responses: wrong id, or deleted by retention."""


@dataclass
class ReplayReport:
    run_id: int
    latest: bool  # is this the most recent run with stored responses?
    dry_run: bool = False
    responses: Counter[str] = field(default_factory=Counter[str])  # replayed, per source
    parsed: Counter[str] = field(default_factory=Counter[str])  # postings, per source
    unreadable: list[str] = field(default_factory=list[str])  # "source raw_fetch #id: why"
    skipped: int = 0  # error responses (not 200) or sources without an adapter
    outside: Counter[str] = field(default_factory=Counter[str])  # not stored (JOB-60)
    stored: StoreReport | None = None
    scored: int = 0  # pre-scores written


def latest_run(engine: Engine) -> int | None:
    """The newest run that still has stored responses."""
    with Session(engine) as s:
        return s.scalar(select(func.max(RawFetch.run_id)))


def replay_run(
    engine: Engine,
    run_id: int | None = None,
    source: str | None = None,
    dry_run: bool = False,
    region: str | None = None,
) -> ReplayReport:
    """Re-parse one run's stored responses and upsert them, optionally only one source, or only
    postings in one region, which must be switched on."""
    area = target_area() if region is None else region_area(region)
    if source is not None and source not in ADAPTERS:
        raise ValueError(f"no adapter for {source!r}; known: {sorted(ADAPTERS)}")
    newest = latest_run(engine)
    run_id = run_id if run_id is not None else newest
    if run_id is None:
        raise NothingToReplay("no stored responses at all yet")
    fetches = raw_fetches_for(engine, run_id, source)
    if not fetches:
        with Session(engine) as s:
            exists = s.get(Run, run_id) is not None
        why = "its raw responses are past retention" if exists else "there is no such run"
        raise NothingToReplay(f"run {run_id}: nothing to replay ({why})")

    report = ReplayReport(run_id=run_id, latest=run_id == newest, dry_run=dry_run)
    if not report.latest:
        log.warning("run %d is not the latest run (%s); replaying older data", run_id, newest)

    with tracer.start_as_current_span("replay") as span:
        span.set_attribute("jobops.run_id", run_id)
        span.set_attribute("jobops.dry_run", dry_run)
        if source:
            span.set_attribute("jobops.source", source)
        if region:
            span.set_attribute("jobops.region", region)
        with Session(engine) as s:
            companies = {
                c.id: (c.name, c.board_slug or "")
                for c in s.execute(select(Company.id, Company.name, Company.board_slug))
            }
        postings: list[NormalizedPosting] = []
        for fetch in fetches:
            if fetch.status_code != 200 or fetch.source not in ADAPTERS:
                report.skipped += 1
                continue
            adapter = ADAPTERS[fetch.source]()
            if not adapter.replays(fetch.url):
                continue
            report.responses[fetch.source] += 1
            name, slug = companies.get(fetch.company_id or -1, ("", ""))
            company = CompanyTarget(
                name=name,
                board_slug=slug,
                company_id=fetch.company_id,
            )
            try:
                parsed = adapter.parse(company, json.loads(fetch.body))
                normalized = [from_source(p, fetch.company_id) for p in parsed]
            except (ValueError, NotImplementedError) as exc:
                report.unreadable.append(f"{fetch.source} raw_fetch #{fetch.id}: {exc}"[:300])
                log.warning("run %d: cannot replay raw fetch %d: %s", run_id, fetch.id, exc)
                continue
            report.parsed[fetch.source] += len(normalized)
            postings += normalized
        postings, report.outside = split_by_area(postings, area)
        span.set_attribute("jobops.outside", sum(report.outside.values()))
        if not dry_run:
            report.stored = store_postings(engine, postings, run_id, replay=True)
            span.set_attribute("jobops.new", report.stored.new)
            span.set_attribute("jobops.changed", report.stored.changed)
            report.scored = score_stale(engine).scored
        span.set_attribute("jobops.parsed", sum(report.parsed.values()))
        span.set_attribute("jobops.unreadable", len(report.unreadable))
    return report


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="python -m jobops.replay", description="Re-parse stored raw responses."
    )
    p.add_argument("--run", type=int, help="run id (default: the latest run)")
    p.add_argument("--source", help=f"one source ({', '.join(ADAPTERS)})")
    p.add_argument("--region", help=f"only postings in one region ({', '.join(REGIONS)})")
    p.add_argument("--dry-run", action="store_true", help="parse only, write nothing")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")

    from jobops.db import make_engine

    engine = make_engine()
    try:
        r = replay_run(engine, a.run, a.source, a.dry_run, a.region)
    except (NothingToReplay, ValueError) as exc:
        raise SystemExit(str(exc)) from exc
    finally:
        engine.dispose()

    what = "dry run of" if r.dry_run else "replayed"
    note = "" if r.latest else " (not the latest run)"
    print(f"{what} run {r.run_id}{note}")
    for name in sorted(r.responses):
        print(
            f"  {name}: {r.responses[name]} responses, {r.parsed[name]} postings, "
            f"{r.outside[name]} outside the area"
        )
    if r.skipped:
        print(f"  skipped {r.skipped} error responses")
    if r.stored:
        print(
            f"  stored {r.stored.postings} postings: {r.stored.new} new, {r.stored.changed} changed"
        )
        print(f"  {r.scored} pre-scores written")
    for line in r.unreadable:
        print(f"  unreadable: {line}")


if __name__ == "__main__":
    main()
