"""Scheduler and worker: ingestion at 08:00, 13:00 and 19:00, plus catch-up (R1),
and the daily retention cleanup at 03:00 (R10).

These are times in ``JOBOPS_TIMEZONE`` (default: India), not on the server's own clock, which
is often UTC (JOB-91). Ingestion also runs at the same three times in US Central time, so six
times a day. It follows daylight saving there: seen from India those runs are an hour earlier
in summer.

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

The cleanup runs at 03:00, when a computer is often off. So a starting worker also queues
one cleanup when none has finished in the last ``CLEANUP_EVERY`` (JOB-68).

With ``JOBOPS_MAIL_ENABLED=true`` the worker also reads the job mailbox, once at the start and
then every hour (JOB-117). A mailbox that cannot be read is a warning; runs carry on.

With ``JOBOPS_INBOX_ENABLED=true`` and a token it also imports the roles of the board check, at the
start and then every hour (JOB-150, ``jobops.inbox``).

Every day at 06:30, at the start and when the inbox brought new jobs, it looks whether the pages of
jobs that no board checks are still there (JOB-166, ``jobops.links``). A page is opened at most
every 12 hours, whatever asks for it.

Every day at 07:00 it looks whether the nightly backup worked, and emails the admin if not (JOB-169,
``jobops.backup_alert``).

With ``JOBOPS_STATS_*`` it also publishes totals of the runs for a public page, at the start and
after every run (JOB-153, ``jobops.public_stats``).

Sleep (JOB-77): Procrastinate waits for the next slot with a timer that stops while the
computer sleeps, so after waking it fires hours late and skips the slots it missed. So a
running worker also makes both checks above by the real clock, every ``CHECK_EVERY``.

Start it with ``python -m jobops.worker`` (compose runs it as the ``worker`` service).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from functools import cache
from zoneinfo import ZoneInfo

from procrastinate import App, PsycopgConnector, RetryStrategy
from procrastinate.jobs import Status
from procrastinate.periodic import MAX_DELAY
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session

from jobops.db import make_engine
from jobops.db.models import Run
from jobops.ingest import fail_interrupted_runs, run_pipeline, start_counters
from jobops.settings import get_settings

log = logging.getLogger(__name__)

#: Slots, crons and log lines are in this time zone. Read once: a change needs a restart.
ZONE = get_settings().jobops_timezone
US_CENTRAL = ZoneInfo("America/Chicago")
#: One zone, and three runs, when ``JOBOPS_TIMEZONE`` already is US Central time.
ZONES = tuple(dict.fromkeys((ZONE, US_CENTRAL)))
SLOTS = tuple(time(hour, tzinfo=zone) for zone in ZONES for hour in (8, 13, 19))
CRON = "0 8,13,19 * * *"
#: Shared by both ingest tasks: Procrastinate refuses to queue a second one while one
#: is still waiting, so runs never pile up.
QUEUEING_LOCK = "ingest"
TASK_NAMES = ("ingest.scheduled", "ingest.catch_up")
MAX_RUNS_PER_SLOT = 3
#: Daily, well away from the ingest slots.
RETENTION_CRON = "0 3 * * *"
#: A starting worker queues a cleanup when none has finished for this long (JOB-68).
CLEANUP_EVERY = timedelta(hours=24)
CLEANUP_TASKS = ("retention.purge", "retention.catch_up")
#: Every hour, away from the full hours of the ingest slots.
MAIL_CRON = "10 * * * *"
#: How often a running worker looks for missed work, in seconds (JOB-77).
CHECK_EVERY = 60.0
#: Every hour, and so about half an hour after the board check starts at 09:08 and 19:08. In its
#: time zone: India is half an hour off, so the same minute there would be too early.
INBOX_CRON = "45 * * * *"
INBOX_ZONE = US_CENTRAL
#: Before the morning run, so that the list is clean for it. The US evening run starts at the
#: same time in winter: the worker does one job at a time, so one waits for the other.
LINKS_CRON = "30 6 * * *"
#: After a nightly backup, when people are awake to read the email.
BACKUP_CRON = "0 7 * * *"
#: The running checks leave a task alone for this long after its last queue event. That
#: covers the moment between a job starting and its run row, and spaces out retries.
INGEST_QUIET = timedelta(minutes=10)
CLEANUP_QUIET = timedelta(hours=1)


def _conninfo() -> str:
    """Procrastinate talks to psycopg directly, so drop SQLAlchemy's driver prefix."""
    return get_settings().sqlalchemy_url().replace("postgresql+psycopg://", "postgresql://", 1)


app = App(connector=PsycopgConnector(conninfo=_conninfo()))


@cache
def engine() -> Engine:
    return make_engine()


async def publish_totals() -> bool:
    """Tell the public page how the runs went. Off unless a bucket for it is set."""
    from jobops.public_stats import publish

    return await asyncio.to_thread(publish, engine(), SLOTS)


async def run_and_publish(trigger: str) -> int:
    """One run, then its totals: also of a run that failed."""
    try:
        run_id, _report = await run_pipeline(engine(), trigger=trigger)
    finally:
        await publish_totals()
    return run_id


@app.task(name="ingest.scheduled", queueing_lock=QUEUEING_LOCK)
async def scheduled_ingest(timestamp: int) -> int:
    """Periodic run. ``timestamp`` is the slot Procrastinate deferred it for."""
    log.info("scheduled run for slot %s", datetime.fromtimestamp(timestamp, ZONE).isoformat())
    return await run_and_publish("scheduled")


for _zone in ZONES:
    _id = "ingest" if _zone == ZONE else "ingest-us"
    app.periodic(cron=CRON, periodic_id=_id, tzinfo=_zone)(scheduled_ingest)


@app.task(name="ingest.catch_up", queueing_lock=QUEUEING_LOCK)
async def catch_up_ingest() -> int:
    return await run_and_publish("catch_up")


@app.periodic(cron=RETENTION_CRON, periodic_id="retention", tzinfo=ZONE)
@app.task(name="retention.purge", queueing_lock="retention")
async def scheduled_retention(timestamp: int) -> int:
    """Delete closed postings and raw responses past retention. Returns rows deleted."""
    from jobops.retention import purge

    report = await asyncio.to_thread(purge, engine())
    return report.postings + report.raw_fetches


@app.task(name="retention.catch_up", queueing_lock="retention")
async def catch_up_retention() -> int:
    """The same cleanup, queued by a starting worker when the daily one was missed."""
    return await scheduled_retention(0)


@app.periodic(cron=MAIL_CRON, periodic_id="mail", tzinfo=ZONE)
@app.task(name="mail.check", queueing_lock="mail")
async def check_mail(timestamp: int = 0) -> int:
    """Store new job emails of every mailbox. Returns how many were new."""
    from jobops.own_mailbox import check_all

    return await asyncio.to_thread(check_all, engine())


@app.periodic(cron=INBOX_CRON, periodic_id="inbox", tzinfo=INBOX_ZONE)
@app.task(name="inbox.check", queueing_lock="inbox")
async def check_inbox(timestamp: int = 0) -> int:
    """Import new files of the board-check inbox. Returns how many roles were new."""
    from jobops.inbox import InboxError, import_new

    try:
        results = await asyncio.to_thread(import_new, engine())
    except InboxError:  # logged; the next hour tries again
        return 0
    new = sum(result.counts.inserted for result in results)
    if new:
        await maybe_check_links()
    return new


@app.periodic(cron=LINKS_CRON, periodic_id="links", tzinfo=ZONE)
@app.task(name="links.check", queueing_lock="links")
async def check_job_links(timestamp: int = 0) -> int:
    """Close jobs on no board whose page says they are gone. Returns how many."""
    from jobops.links import check_links

    return (await asyncio.to_thread(check_links, engine()))["closed"]


@app.periodic(cron=BACKUP_CRON, periodic_id="backup", tzinfo=ZONE)
@app.task(
    name="backup.check", queueing_lock="backup", retry=RetryStrategy(max_attempts=5, wait=600)
)
async def check_backup(timestamp: int = 0) -> int:
    """Email the admin when the database was not backed up. Returns how many emails were sent."""
    from jobops.backup_alert import check_backups

    return await asyncio.to_thread(check_backups, engine(), datetime.now(UTC))


def last_slot(now: datetime) -> datetime:
    """The most recent slot at or before ``now``, in the time zone it belongs to."""
    return max(
        start
        for slot in SLOTS
        for back in (0, 1)
        if (start := datetime.combine(_date_in(slot, now) - timedelta(days=back), slot)) <= now
    )


def _date_in(slot: time, now: datetime) -> date:
    return now.astimezone(slot.tzinfo).date()


@cache
def _warn_giving_up(slot: datetime) -> None:
    """Cached, so that the check every minute says it once per slot."""
    log.warning("%d runs failed since %s: not catching up", MAX_RUNS_PER_SLOT, slot.isoformat())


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
            _warn_giving_up(slot)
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
    now = now or datetime.now(UTC)
    if not await asyncio.to_thread(needs_catch_up, engine(), now):
        return False
    from procrastinate.exceptions import AlreadyEnqueued

    try:
        await catch_up_ingest.defer_async()
    except AlreadyEnqueued:
        return False
    log.info("missed the %s run: queued one catch-up run", last_slot(now).strftime("%H:%M %Z"))
    return True


def needs_cleanup(db: Engine, now: datetime) -> bool:
    """True when no cleanup finished within ``CLEANUP_EVERY`` and none is waiting or going."""
    with Session(db) as s:
        found = s.execute(
            text(
                "SELECT"
                " bool_or(j.status IN ('todo', 'doing')),"
                " max(e.at) FILTER (WHERE e.type = 'succeeded')"
                " FROM procrastinate_jobs j"
                " LEFT JOIN procrastinate_events e ON e.job_id = j.id"
                " WHERE j.task_name = ANY(:names)"
            ),
            {"names": list(CLEANUP_TASKS)},
        ).one()
    waiting, last = found
    if waiting:
        return False
    return last is None or now - last >= CLEANUP_EVERY


async def maybe_clean_up(now: datetime | None = None) -> bool:
    """Queue one cleanup if the daily one was missed. Returns True if queued."""
    now = now or datetime.now(UTC)
    if not await asyncio.to_thread(needs_cleanup, engine(), now):
        return False
    from procrastinate.exceptions import AlreadyEnqueued

    try:
        await catch_up_retention.defer_async()
    except AlreadyEnqueued:
        return False
    log.info("no cleanup in the last %d hours: queued one", CLEANUP_EVERY // timedelta(hours=1))
    return True


async def maybe_check_mail() -> bool:
    """Queue one check of the mailboxes. Returns True if queued."""
    from procrastinate.exceptions import AlreadyEnqueued

    try:
        await check_mail.defer_async()
    except AlreadyEnqueued:
        return False
    return True


async def maybe_check_inbox() -> bool:
    """Queue one import from the inbox, when it is on. Returns True if queued."""
    from procrastinate.exceptions import AlreadyEnqueued

    if not get_settings().inbox_on:
        return False
    try:
        await check_inbox.defer_async()
    except AlreadyEnqueued:
        return False
    return True


async def maybe_check_links() -> bool:
    """Queue one look at the pages that are due. Returns True if queued."""
    from procrastinate.exceptions import AlreadyEnqueued

    if not get_settings().jobops_link_check:
        return False
    try:
        await check_job_links.defer_async()
    except AlreadyEnqueued:
        return False
    return True


def recently_active(db: Engine, tasks: Sequence[str], since: datetime) -> bool:
    """True when a job of these tasks was queued, started or ended after ``since``."""
    with Session(db) as s:
        found = s.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM procrastinate_jobs j"
                " JOIN procrastinate_events e ON e.job_id = j.id"
                " WHERE j.task_name = ANY(:names) AND e.at > :since)"
            ),
            {"names": list(tasks), "since": since},
        )
    return bool(found)


async def check_missed(now: datetime | None = None) -> None:
    """Queue the run and the cleanup that a running worker missed, if any."""
    now = now or datetime.now(UTC)
    if get_settings().jobops_catch_up and not await asyncio.to_thread(
        recently_active, engine(), TASK_NAMES, now - INGEST_QUIET
    ):
        await maybe_catch_up(now)
    if not await asyncio.to_thread(recently_active, engine(), CLEANUP_TASKS, now - CLEANUP_QUIET):
        await maybe_clean_up(now)


async def watch_clock(every: float = CHECK_EVERY) -> None:
    """Look for missed work until cancelled. An error is logged and the next check goes on."""
    while True:
        await asyncio.sleep(every)
        try:
            await check_missed()
        except Exception:
            log.exception("the check for missed runs failed; trying again in %.0f s", every)


async def main_async() -> None:
    async with app.open_async():
        await recover()
        await maybe_catch_up()
        await maybe_clean_up()
        await maybe_check_mail()
        await maybe_check_inbox()
        await maybe_check_links()
        await publish_totals()
        watch = asyncio.create_task(watch_clock())
        try:
            await app.run_worker_async(install_signal_handlers=True)
        finally:
            watch.cancel()


def main() -> None:
    from jobops.telemetry import configure_logging, setup_telemetry

    configure_logging()
    setup_telemetry()
    start_counters()
    asyncio.run(main_async())


if __name__ == "__main__":
    main()
