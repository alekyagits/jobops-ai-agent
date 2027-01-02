"""Totals about the runs, for a public page such as a portfolio (JOB-153).

JobOps itself is private, so a public page cannot ask it anything. After every run, and when it
starts, the worker instead writes one small JSON file to a public bucket of its own, and the
page reads that. It is off until ``JOBOPS_STATS_*`` is set.

Everyone can read the file, so it holds counts and times only: never a job, a company, an
application or anything about a person. ``collect`` lists every field; a test keeps it so.

``python -m jobops.public_stats`` prints the file, and ``--publish`` also uploads it.
"""

from __future__ import annotations

import argparse
import json
import logging
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, distinct, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from jobops.bucket import Bucket
from jobops.db.models import (
    PERSONAL_SOURCES,
    AgentScore,
    EvalResult,
    PostingSource,
    Prescore,
    Profile,
    Run,
    User,
)
from jobops.settings import Settings, get_settings
from jobops.source_health import source_health

log = logging.getLogger(__name__)

#: Raise it when a field changes its meaning or goes away: the page refuses other versions.
VERSION = 1
KEY = "jobops-stats.json"
DAYS = 30
#: A scheduled run that started this long after its slot was late, for example after sleep.
ON_TIME = timedelta(minutes=15)
#: A slot counts as missed only after this long: its run may be going, or be tried again.
DUE_AFTER = timedelta(minutes=30)
#: Slots outside the main time zone (the US ones) count from this day on. Before it they did
#: not run, and would all show as missed.
OTHER_ZONES_SINCE = date(2027, 1, 9)
#: A run that found jobs, even if some sources had errors.
GOOD = ("succeeded", "partial")


@dataclass(frozen=True)
class RunFacts:
    started_at: datetime
    status: str
    trigger: str


def collect(engine: Engine, settings: Settings, slots: Sequence[time], now: datetime) -> Any:
    """Everything that is published. Runs started by hand are left out of the days.

    ``slots`` carry their time zones; all are published as times in ``JOBOPS_TIMEZONE``."""
    zone = settings.jobops_timezone
    first = now.astimezone(zone).date() - timedelta(days=DAYS - 1)
    with Session(engine) as s:
        runs = [
            RunFacts(started_at, status, trigger)
            for started_at, status, trigger in s.execute(
                select(Run.started_at, Run.status, Run.trigger)
                .where(Run.trigger != "manual")
                .where(Run.started_at >= datetime.combine(first, time(), zone))
            )
        ]
        oldest = s.scalar(select(func.min(Run.started_at)).where(Run.trigger != "manual"))
        good = s.scalar(select(func.max(Run.finished_at)).where(Run.status.in_(GOOD)))
        latest = s.scalar(
            select(Run)
            .where(Run.finished_at.is_not(None), Run.trigger != "manual")
            .order_by(Run.id.desc())
            .limit(1)
        )
        profiles = s.scalars(
            select(Profile.id)
            .join(User, User.id == Profile.user_id)
            .where(User.name == settings.jobops_user)
        ).all()
        latest_run = _latest_run(s, latest, profiles) if latest else None
        ranking = _ranking(s, profiles)
    health = source_health(engine)
    return {
        "version": VERSION,
        "published_at": _utc(now),
        "schedule": {"timezone": str(zone), "slots": _times(slots, zone, now)},
        "last_good_run_at": _utc(good) if good else None,
        "latest_run": latest_run,
        "sources": {
            "on": len(health),
            "healthy": sum(not found.failed_runs for found in health.values()),
        },
        "ranking": ranking,
        "days": days(runs, oldest, slots, zone, now),
    }


def _times(slots: Sequence[time], zone: ZoneInfo, now: datetime) -> list[str]:
    """When the slots are in ``zone`` today: US daylight saving moves some of them."""
    today = now.astimezone(zone).date()
    return sorted(f"{datetime.combine(today, slot).astimezone(zone):%H:%M}" for slot in slots)


def _latest_run(s: Session, run: Run, profiles: Sequence[int]) -> dict[str, Any]:
    """From what was fetched to what was scored. Each number counts part of the one before."""
    fetched = sum(c.get("fetched", 0) for c in run.counts.values())
    jobs = (
        select(PostingSource.posting_id)
        .distinct()
        .where(PostingSource.last_run_id == run.id)
        .where(PostingSource.source.not_in(PERSONAL_SOURCES))
    )

    def scored(table: type[Prescore] | type[AgentScore]) -> int:
        return (
            s.scalar(
                select(func.count(distinct(table.posting_id)))
                .where(table.profile_id.in_(profiles))
                .where(table.posting_id.in_(jobs))
            )
            or 0
        )

    assert run.finished_at is not None  # noqa: S101 - the query asks for finished runs
    return {
        "started_at": _utc(run.started_at),
        "finished_at": _utc(run.finished_at),
        "seconds": round((run.finished_at - run.started_at).total_seconds()),
        "status": run.status,
        "fetched": fetched,
        "in_area": fetched - sum(c.get("outside", 0) for c in run.counts.values()),
        "jobs": s.scalar(select(func.count()).select_from(jobs.subquery())) or 0,
        "new": sum(c.get("new", 0) for c in run.counts.values()),
        "rule_scored": scored(Prescore),
        "ai_scored": scored(AgentScore),
    }


def _ranking(s: Session, profiles: Sequence[int]) -> dict[str, Any] | None:
    """The newest check of the ranking, for the profile with the most rated jobs."""
    newest = (
        select(EvalResult)
        .where(EvalResult.profile_id.in_(profiles))
        .ext(distinct_on(EvalResult.profile_id))
        .order_by(EvalResult.profile_id, EvalResult.evaluated_at.desc(), EvalResult.id.desc())
    )
    best = max(s.scalars(newest), key=lambda result: result.labelled, default=None)
    if best is None:
        return None
    return {
        "precision_at_10": best.precision_at_10,
        "rated_jobs": best.labelled,
        "measured_at": _utc(best.evaluated_at),
    }


def days(
    runs: Iterable[RunFacts],
    oldest: datetime | None,
    slots: Sequence[time],
    zone: ZoneInfo,
    now: datetime,
) -> list[dict[str, Any]]:
    """How the slots of the last 30 days went, oldest day first.

    A run belongs to the last slot before it. A slot is on time when its first run was the
    scheduled one and worked, caught up when a later or a late one did, and missed otherwise.
    Slots before the first run ever, or not due yet, are not counted. Each slot counts for
    its date in ``zone``."""
    today = now.astimezone(zone).date()
    dates = [today - timedelta(days=back) for back in range(DAYS - 1, -1, -1)]
    # The evening slot of another zone can be on the next date here, or on the one before
    around = [dates[0] - timedelta(days=1), *dates, today + timedelta(days=1)]
    starts = sorted(
        start
        for day in around
        for slot in slots
        if slot.tzinfo == zone or day >= OTHER_ZONES_SINCE
        if (start := datetime.combine(day, slot).astimezone(zone)).date() in dates
    )
    by_slot: dict[datetime, list[RunFacts]] = defaultdict(list)
    for run in sorted(runs, key=lambda r: r.started_at):
        before = [start for start in starts if start <= run.started_at]
        if before:
            by_slot[before[-1]].append(run)

    counts: dict[date, dict[str, int]] = {
        day: {"on_time": 0, "caught_up": 0, "missed": 0} for day in dates
    }
    for start in starts:
        if state := _slot_state(start, by_slot[start], oldest, now):
            counts[start.date()][state] += 1
    worst_first = ("missed", "caught_up", "on_time")
    return [
        {
            "date": day.isoformat(),
            "state": next((state for state in worst_first if found[state]), "no_data"),
            **found,
        }
        for day, found in counts.items()
    ]


def _slot_state(
    start: datetime, runs: Sequence[RunFacts], oldest: datetime | None, now: datetime
) -> str | None:
    if any(run.status in GOOD for run in runs):
        first = runs[0]
        on_time = (
            first.trigger == "scheduled"
            and first.status in GOOD
            and first.started_at - start <= ON_TIME
        )
        return "on_time" if on_time else "caught_up"
    going = any(run.status == "running" for run in runs)
    before_the_first_run = oldest is None or (start < oldest and not runs)
    if going or before_the_first_run or now - start < DUE_AFTER:
        return None
    return "missed"


def _utc(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def stats_bucket(settings: Settings) -> Bucket | None:
    """The public bucket, or None while its settings are empty."""
    if not settings.jobops_stats_bucket:
        return None
    return Bucket(
        endpoint=settings.jobops_stats_endpoint.rstrip("/"),
        name=settings.jobops_stats_bucket,
        key_id=settings.jobops_stats_key_id,
        secret_key=settings.jobops_stats_secret_key.get_secret_value(),
        region=settings.jobops_stats_region,
    )


def publish(
    engine: Engine, slots: Sequence[time], now: datetime | None = None, bucket: Bucket | None = None
) -> bool:
    """Upload the totals. Returns False when it is off or did not work: a page with older
    numbers must never fail a run."""
    settings = get_settings()
    bucket = bucket or stats_bucket(settings)
    if bucket is None:
        return False
    try:
        found = collect(engine, settings, slots, now or datetime.now(UTC))
        bucket.put(KEY, json.dumps(found).encode(), "application/json")
    except Exception:
        log.exception("the public totals were not published; the next run tries again")
        return False
    log.info("published the public totals")
    return True


def main(argv: list[str] | None = None) -> None:
    from jobops.db import make_engine
    from jobops.worker import SLOTS

    p = argparse.ArgumentParser(
        prog="python -m jobops.public_stats", description="Print the totals for the public page"
    )
    p.add_argument("--publish", action="store_true", help="also upload them to the public bucket")
    a = p.parse_args(argv)
    engine = make_engine()
    try:
        print(json.dumps(collect(engine, get_settings(), SLOTS, datetime.now(UTC)), indent=2))
        if a.publish and not publish(engine, SLOTS):
            raise SystemExit("not published: JOBOPS_STATS_* is empty, or see the error above")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
