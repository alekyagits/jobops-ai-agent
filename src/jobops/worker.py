"""Scheduler and worker: ingestion at 08:00, 13:00 and 19:00 IST, plus catch-up (R1),
and the daily retention cleanup at 03:00 IST (R10).

Procrastinate (a Postgres-backed task queue) defers ``ingest.scheduled`` at each slot,
and this worker runs it. One task is one run over every source: sources already run
concurrently and fail independently inside it, and one run row holds the counts per
source.

Catch-up (R1.2): when the worker starts, it looks for the most recent slot. If no run
since then is going or got anything done, and no ingest job is already queued, it queues
exactly one ``ingest.catch_up``. Several missed slots still give one catch-up. A slot
missed by less than Procrastinate's own 10-minute grace window is left to Procrastinate,
which defers it itself, so the two never double up.

A worker that is killed cannot record how its run ended. So before catching up, a starting
worker marks such runs failed (JOB-65). A failed run is caught up, but a slot gets at most
``MAX_RUNS_PER_SLOT`` runs, so one that keeps killing the worker does not hit the job
boards over and over.

Start it with ``python -m jobops.worker`` (compose runs it as the ``worker`` service).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, time, timedelta
from functools import cache
from zoneinfo import ZoneInfo

from procrastinate import App, PsycopgConnector
from procrastinate.jobs import Status
from procrastinate.periodic import MAX_DELAY
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from jobops.db import make_engine
from jobops.db.models import Run
from jobops.ingest import fail_interrupted_runs, run_pipeline
from jobops.settings import get_settings

log = logging.getLogger(__name__)

IST = ZoneInfo("Asia/Kolkata")
SLOTS = (time(8, 0), time(13, 0), time(19, 0))
CRON = "0 8,13,19 * * *"
#: Shared by both ingest tasks: Procrastinate refuses to queue a second one while one
#: is still waiting, so runs never pile up.
QUEUEING_LOCK = "ingest"
TASK_NAMES = ("ingest.scheduled", "ingest.catch_up")
MAX_RUNS_PER_SLOT = 3
#: Daily, well away from the ingest slots. A missed day needs no catch-up: the next
#: cleanup deletes everything past retention anyway.
RETENTION_CRON = "0 3 * * *"


def _conninfo() -> str:
    """Procrastinate talks to psycopg directly, so drop SQLAlchemy's driver prefix."""
    return get_settings().sqlalchemy_url().replace("postgresql+psycopg://", "postgresql://", 1)


app = App(connector=PsycopgConnector(conninfo=_conninfo()))


@cache
def engine() -> Engine:
    return make_engine()


@app.periodic(cron=CRON, periodic_id="ingest", tzinfo=IST)
@app.task(name="ingest.scheduled", queueing_lock=QUEUEING_LOCK)
async def scheduled_ingest(timestamp: int) -> int:
    """Periodic run. ``timestamp`` is the slot Procrastinate deferred it for."""
    log.info("scheduled run for slot %s", datetime.fromtimestamp(timestamp, IST).isoformat())
    run_id, _report = await run_pipeline(engine(), trigger="scheduled")
    return run_id


@app.task(name="ingest.catch_up", queueing_lock=QUEUEING_LOCK)
async def catch_up_ingest() -> int:
    run_id, _report = await run_pipeline(engine(), trigger="catch_up")
    return run_id


@app.periodic(cron=RETENTION_CRON, periodic_id="retention", tzinfo=IST)
@app.task(name="retention.purge", queueing_lock="retention")
async def scheduled_retention(timestamp: int) -> int:
    """Delete closed postings and raw responses past retention. Returns rows deleted."""
    from jobops.retention import purge

    report = await asyncio.to_thread(purge, engine())
    return report.postings + report.raw_fetches


def last_slot(now: datetime) -> datetime:
    """The most recent 08:00/13:00/19:00 IST slot at or before ``now``."""
    local = now.astimezone(IST)
    for day in (local.date(), local.date() - timedelta(days=1)):
        for slot in reversed(SLOTS):
            candidate = datetime.combine(day, slot, IST)
            if candidate <= local:
                return candidate
    raise AssertionError("unreachable: yesterday's 19:00 is always in the past")


def needs_catch_up(db: Engine, now: datetime) -> bool:
    """True when the last slot was missed or its runs failed, and nothing is queued."""
    slot = last_slot(now)
    with Session(db) as s:
        runs = s.scalars(
            select(Run.status).where(Run.trigger != "manual", Run.started_at >= slot)
        ).all()
        if not runs and (now - slot).total_seconds() <= MAX_DELAY:
            return False  # within Procrastinate's grace window: it defers the slot itself
        if any(status != "failed" for status in runs):
            return False
        if len(runs) >= MAX_RUNS_PER_SLOT:
            log.warning("%d runs failed since %s: not catching up", len(runs), slot.isoformat())
            return False
        pending = s.scalar(
            text(
                "SELECT count(*) FROM procrastinate_jobs "
                "WHERE task_name = ANY(:names) AND status = 'todo'"
            ),
            {"names": list(TASK_NAMES)},
        )
    return not pending


async def recover() -> None:
    """Close what a killed worker left open: its run and its queue jobs."""
    for run_id in await asyncio.to_thread(fail_interrupted_runs, engine()):
        log.warning("run %d was interrupted: marked failed", run_id, extra={"run_id": run_id})
    # Jobs of workers without a heartbeat for 30 s. After a quicker restart they stay until
    # the next start, which is harmless: catch-up looks at runs, not at these.
    for job in await app.job_manager.get_stalled_jobs():
        if job.id is not None:
            await app.job_manager.finish_job_by_id_async(job.id, Status.FAILED, delete_job=False)
            log.warning("queue job %d (%s) was interrupted: marked failed", job.id, job.task_name)


async def maybe_catch_up(now: datetime | None = None) -> bool:
    """Queue one catch-up run if the last slot was missed. Returns True if queued.
    ``JOBOPS_CATCH_UP=false`` turns this off."""
    if not get_settings().jobops_catch_up:
        log.info("catch-up is off (JOBOPS_CATCH_UP=false)")
        return False
    now = now or datetime.now(IST)
    if not await asyncio.to_thread(needs_catch_up, engine(), now):
        return False
    from procrastinate.exceptions import AlreadyEnqueued

    try:
        await catch_up_ingest.defer_async()
    except AlreadyEnqueued:
        return False
    log.info("missed the %s IST run: queued one catch-up run", last_slot(now).strftime("%H:%M"))
    return True


async def main_async() -> None:
    async with app.open_async():
        await recover()
        await maybe_catch_up()
        await app.run_worker_async(install_signal_handlers=True)


def main() -> None:
    from jobops.telemetry import configure_logging, setup_telemetry

    configure_logging()
    setup_telemetry()
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
