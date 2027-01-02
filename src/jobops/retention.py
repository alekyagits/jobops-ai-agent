"""14-day retention (R10, JOB-34), shorter for raw responses (JOB-90).

Deletes, once a day:

* postings closed more than ``JOBOPS_RETENTION_DAYS`` (default 14) ago, with their
  ``posting_source`` rows;
* ``raw_fetch`` rows fetched more than ``JOBOPS_RAW_RETENTION_DAYS`` ago (default: the
  same as ``JOBOPS_RETENTION_DAYS``). Raw responses are most of the database and are only
  needed to replay a recent run, so a few days is usually enough.

A dry run counts the rows and the space their bodies take, before anything is deleted.
Postgres reuses the freed space for new rows; the table file itself does not shrink.

* accounts closed more than 60 days ago (``jobops.accounts``, JOB-128), with everything that
  belongs to them, also the jobs that only they added by hand;
* requests to join that nobody answered for 30 days.

Open postings and ``run`` rows are never deleted here.

**Tracked postings are never deleted.** Any table that points at ``posting`` with a
foreign key (saved jobs, applications, tailored resumes: M4 and M5) protects the
postings it references. The tables are found in the database catalog at run time, so a
table added later is covered without touching this module. Those tables should also use
``ON DELETE RESTRICT``, so Postgres itself refuses such a delete.

``python -m jobops.retention [--dry-run] [--days N] [--raw-days N]`` runs it by hand; the
worker runs it daily.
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
    update,
)

from jobops.db.models import (
    AccessRequest,
    AccountEvent,
    Posting,
    PostingSource,
    RawFetch,
    User,
)
from jobops.settings import get_settings

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

#: The data of an account whose access was removed, and a request nobody answered (JOB-128)
KEPT_FOR = timedelta(days=60)
REQUEST_LASTS = timedelta(days=30)

#: Child tables that belong to a posting and go with it, so they do not protect it.
OWNED_BY_POSTING = frozenset(
    {
        "posting_source",
        "prescore",
        "agent_score",
        "tailor_request",
        "job_skills",
        "inbox_role",
        "link_check",
    }
)


@dataclass(frozen=True)
class RetentionReport:
    cutoff: datetime
    postings: int  # closed postings deleted (or that would be, on a dry run)
    raw_fetches: int  # raw responses deleted
    kept_tracked: int  # closed and old, but kept because something tracks them
    dry_run: bool = False
    raw_cutoff: datetime | None = None  # raw responses fetched before this go
    raw_bytes: int = 0  # stored size of the raw responses deleted
    raw_kept: int = 0  # raw responses that stay
    raw_kept_bytes: int = 0
    accounts: int = 0  # closed accounts deleted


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
    raw_days: int | None = None,
) -> RetentionReport:
    """Delete what is past retention, in one transaction. ``dry_run`` only counts.

    ``raw_days`` (default ``JOBOPS_RAW_RETENTION_DAYS``, else ``days``) is for raw responses."""
    settings = get_settings()
    days = days if days is not None else settings.jobops_retention_days
    raw_days = raw_days if raw_days is not None else settings.jobops_raw_retention_days or days
    if days < 1 or raw_days < 1:
        raise ValueError("retention must be at least 1 day")
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=days)
    raw_cutoff = now - timedelta(days=raw_days)
    old_closed = and_(Posting.status == "closed", Posting.closed_at < cutoff)
    old_raw = RawFetch.fetched_at < raw_cutoff

    with tracer.start_as_current_span("retention") as span, engine.begin() as conn:
        tracked = _tracked(conn)
        deletable = old_closed if tracked is None else and_(old_closed, ~tracked)
        kept = 0
        if tracked is not None:
            kept = conn.scalar(select(func.count()).where(old_closed, tracked)) or 0
        sizes = conn.execute(
            select(
                old_raw,
                func.count(),
                func.coalesce(func.sum(func.pg_column_size(RawFetch.body)), 0),
            )
            .select_from(RawFetch)
            .group_by(old_raw)
        ).all()
        by_age = {bool(old): (int(n), int(size)) for old, n, size in sizes}
        raw, raw_bytes = by_age.get(True, (0, 0))
        raw_kept, raw_kept_bytes = by_age.get(False, (0, 0))
        if dry_run:
            postings = conn.scalar(select(func.count()).where(deletable)) or 0
        else:
            postings = conn.execute(delete(Posting).where(deletable)).rowcount
            raw = conn.execute(delete(RawFetch).where(old_raw)).rowcount
            conn.execute(
                delete(AccessRequest).where(AccessRequest.created_at < now - REQUEST_LASTS)
            )
        accounts = _closed_accounts(conn, now, dry_run)
        span.set_attribute("jobops.retention.postings", postings)
        span.set_attribute("jobops.retention.raw_fetches", raw)
        span.set_attribute("jobops.retention.raw_bytes", raw_bytes)
        span.set_attribute("jobops.retention.kept_tracked", kept)
        span.set_attribute("jobops.retention.dry_run", dry_run)
    report = RetentionReport(
        cutoff,
        postings,
        raw,
        kept,
        dry_run,
        raw_cutoff,
        raw_bytes,
        raw_kept,
        raw_kept_bytes,
        accounts,
    )
    log.info(
        "retention%s: %d closed postings older than %s; %d tracked kept; "
        "%d raw responses (%s) older than %s, %d (%s) kept",
        " (dry run)" if dry_run else "",
        postings,
        cutoff.date().isoformat(),
        kept,
        raw,
        megabytes(raw_bytes),
        raw_cutoff.date().isoformat(),
        raw_kept,
        megabytes(raw_kept_bytes),
    )
    if accounts:
        log.info("retention: %d closed accounts%s", accounts, " (dry run)" if dry_run else "")
    return report


def _closed_accounts(conn: Connection, now: datetime, dry_run: bool) -> int:
    """Delete the accounts whose time is over; how many there are."""
    over = conn.execute(
        select(User.id, User.name).where(User.closed_at < now - KEPT_FOR).with_for_update()
    ).all()
    if dry_run or not over:
        return len(over)
    ids, names = [row.id for row in over], [row.name for row in over]
    by_hand = list(
        conn.scalars(select(PostingSource.posting_id).where(PostingSource.added_by.in_(ids)))
    )
    conn.execute(delete(User).where(User.id.in_(ids)))  # their data goes with them
    conn.execute(
        delete(Posting).where(
            Posting.id.in_(by_hand),
            ~exists().where(PostingSource.posting_id == Posting.id),
        )
    )
    for column in (AccountEvent.subject, AccountEvent.actor):
        conn.execute(
            update(AccountEvent).where(column.in_(names)).values({column: "a deleted account"})
        )
    return len(over)


def megabytes(size: int) -> str:
    """``1_500_000`` -> ``"1.4 MB"`` (stored size, after Postgres compression)."""
    return f"{size / 2**20:,.1f} MB"


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m jobops.retention", description=__doc__)
    p.add_argument("--dry-run", action="store_true", help="count only, delete nothing")
    p.add_argument("--days", type=int, help="override JOBOPS_RETENTION_DAYS")
    p.add_argument("--raw-days", type=int, help="override JOBOPS_RAW_RETENTION_DAYS")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s")
    log.setLevel(logging.INFO)

    from jobops.db import make_engine

    engine = make_engine()
    try:
        r = purge(engine, days=a.days, dry_run=a.dry_run, raw_days=a.raw_days)
    finally:
        engine.dispose()
    verb = "would delete" if r.dry_run else "deleted"
    raw_cutoff = r.raw_cutoff or r.cutoff
    print(
        f"{verb} {r.postings} closed postings closed before {r.cutoff:%Y-%m-%d %H:%M} UTC; "
        f"kept {r.kept_tracked} tracked\n"
        f"{verb} {r.raw_fetches} raw responses ({megabytes(r.raw_bytes)}) fetched before "
        f"{raw_cutoff:%Y-%m-%d %H:%M} UTC; {r.raw_kept} ({megabytes(r.raw_kept_bytes)}) stay\n"
        f"{verb} {r.accounts} accounts closed more than {KEPT_FOR.days} days ago"
    )


if __name__ == "__main__":
    main()
