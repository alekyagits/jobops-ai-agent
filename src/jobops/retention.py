"""14-day retention (R10, JOB-34).

Deletes, once a day:

* postings closed more than ``JOBOPS_RETENTION_DAYS`` (default 14) ago, with their
  ``posting_source`` rows;
* ``raw_fetch`` rows fetched more than that long ago.

Open postings and ``run`` rows are never deleted here.

**Tracked postings are never deleted.** Any table that points at ``posting`` with a
foreign key (saved jobs, applications, tailored resumes: M4 and M5) protects the
postings it references. The tables are found in the database catalog at run time, so a
table added later is covered without touching this module. Those tables should also use
``ON DELETE RESTRICT``, so Postgres itself refuses such a delete.

``python -m jobops.retention [--dry-run]`` runs it by hand; the worker runs it daily.
"""

from __future__ import annotations

import argparse
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from opentelemetry import trace
from sqlalchemy import (
    ColumnElement,
    Connection,
    Engine,
    MetaData,
    Table,
    and_,
    delete,
    exists,
    func,
    or_,
    select,
    text,
)

from jobops.db.models import Posting, RawFetch
from jobops.settings import get_settings

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

#: Child tables that belong to a posting and go with it, so they do not protect it.
OWNED_BY_POSTING = frozenset(
    {"posting_source", "prescore", "agent_score", "tailor_request", "job_skills"}
)


@dataclass(frozen=True)
class RetentionReport:
    cutoff: datetime
    postings: int  # closed postings deleted (or that would be, on a dry run)
    raw_fetches: int  # raw responses deleted
    kept_tracked: int  # closed and old, but kept because something tracks them
    dry_run: bool = False


def tracking_references(conn: Connection) -> list[tuple[str, str]]:
    """(table, column) pairs whose foreign keys point at ``posting``, owned ones aside."""
    rows = conn.execute(
        text(
            """
            SELECT c.conrelid::regclass::text AS tbl, a.attname AS col
            FROM pg_constraint c
            JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
            WHERE c.contype = 'f' AND c.confrelid = 'posting'::regclass
            ORDER BY 1, 2
            """
        )
    )
    return [(tbl, col) for tbl, col in rows if tbl not in OWNED_BY_POSTING]


def _tracked(conn: Connection) -> ColumnElement[bool] | None:
    """True for postings some tracking table points at; None when there is none yet."""
    meta = MetaData()
    checks: list[ColumnElement[bool]] = []
    for name, column in tracking_references(conn):
        schema, _, table_name = name.rpartition(".")
        table = Table(table_name.strip('"'), meta, schema=schema or None, autoload_with=conn)
        checks.append(exists().where(table.c[column] == Posting.id))
    return or_(*checks) if checks else None


def purge(
    engine: Engine,
    days: int | None = None,
    now: datetime | None = None,
    dry_run: bool = False,
) -> RetentionReport:
    """Delete what is past retention, in one transaction. ``dry_run`` only counts."""
    days = days if days is not None else get_settings().jobops_retention_days
    if days < 1:
        raise ValueError("retention must be at least 1 day")
    cutoff = (now or datetime.now(UTC)) - timedelta(days=days)
    old_closed = and_(Posting.status == "closed", Posting.closed_at < cutoff)
    old_raw = RawFetch.fetched_at < cutoff

    with tracer.start_as_current_span("retention") as span, engine.begin() as conn:
        tracked = _tracked(conn)
        deletable = old_closed if tracked is None else and_(old_closed, ~tracked)
        kept = 0
        if tracked is not None:
            kept = conn.scalar(select(func.count()).where(old_closed, tracked)) or 0
        if dry_run:
            postings = conn.scalar(select(func.count()).where(deletable)) or 0
            raw = conn.scalar(select(func.count()).select_from(RawFetch).where(old_raw)) or 0
        else:
            postings = conn.execute(delete(Posting).where(deletable)).rowcount
            raw = conn.execute(delete(RawFetch).where(old_raw)).rowcount
        span.set_attribute("jobops.retention.postings", postings)
        span.set_attribute("jobops.retention.raw_fetches", raw)
        span.set_attribute("jobops.retention.kept_tracked", kept)
        span.set_attribute("jobops.retention.dry_run", dry_run)
    report = RetentionReport(cutoff, postings, raw, kept, dry_run)
    log.info(
        "retention%s: %d closed postings and %d raw responses older than %s; %d tracked kept",
        " (dry run)" if dry_run else "",
        postings,
        raw,
        cutoff.date().isoformat(),
        kept,
    )
    return report


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m jobops.retention", description=__doc__)
    p.add_argument("--dry-run", action="store_true", help="count only, delete nothing")
    p.add_argument("--days", type=int, help="override JOBOPS_RETENTION_DAYS")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    log.setLevel(logging.INFO)

    from jobops.db import make_engine

    engine = make_engine()
    try:
        r = purge(engine, days=a.days, dry_run=a.dry_run)
    finally:
        engine.dispose()
    verb = "would delete" if r.dry_run else "deleted"
    print(
        f"{verb} {r.postings} closed postings and {r.raw_fetches} raw responses "
        f"older than {r.cutoff:%Y-%m-%d %H:%M} UTC; kept {r.kept_tracked} tracked"
    )


if __name__ == "__main__":
    main()
