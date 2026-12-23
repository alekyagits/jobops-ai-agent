"""Scheduler: slots in IST, exactly one catch-up after a missed run, one trace per run."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import croniter
import httpx2 as httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from procrastinate import PsycopgConnector
from procrastinate.testing import InMemoryConnector
from sqlalchemy import Engine, delete, text
from sqlalchemy.orm import Session

import jobops.ingest
import jobops.sources.base
from jobops import worker
from jobops.db.models import Company, Run
from jobops.ingest import fail_interrupted_runs, run_pipeline, start_run
from jobops.settings import INDIA as IST
from jobops.settings import get_settings
from jobops.sources import PoliteClient
from jobops.watchlist import Entry, sync

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=IST)


# --- schedule ---------------------------------------------------------------------


def periodic(task_name: str) -> Any:
    registry = worker.app.periodic_registry.periodic_tasks  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    [task] = [t for t in registry.values() if t.task.name == task_name]  # pyright: ignore[reportUnknownVariableType, reportUnknownMemberType]
    return task  # pyright: ignore[reportUnknownVariableType]


def test_periodic_task_fires_at_the_three_ist_slots() -> None:
    task = periodic("ingest.scheduled")
    assert (task.cron, task.tzinfo) == (worker.CRON, IST)

    it = croniter.croniter(task.cron, at(8, 6))
    fires = [it.get_next(datetime) for _ in range(4)]
    assert fires == [at(8, 8), at(8, 13), at(8, 19), at(9, 8)]
    assert all(f.utcoffset() == timedelta(hours=5, minutes=30) for f in fires)


def test_retention_runs_daily_at_three_ist() -> None:
    task = periodic("retention.purge")
    assert (task.cron, task.tzinfo) == (worker.RETENTION_CRON, IST)
    it = croniter.croniter(task.cron, at(8, 6))
    assert [it.get_next(datetime) for _ in range(2)] == [at(9, 3), at(10, 3)]


async def test_retention_task_purges(monkeypatch: pytest.MonkeyPatch) -> None:
    from jobops import retention

    calls: list[object] = []

    def fake_purge(engine: object) -> retention.RetentionReport:
        calls.append(engine)
        return retention.RetentionReport(at(8, 3), postings=2, raw_fetches=5, kept_tracked=1)

    monkeypatch.setattr(retention, "purge", fake_purge)
    monkeypatch.setattr(worker, "engine", lambda: "engine")
    assert await worker.scheduled_retention(0) == 7
    assert calls == ["engine"]


@pytest.mark.parametrize(
    ("now", "slot"),
    [
        (at(8, 7, 59), at(7, 19)),  # before 08:00: yesterday evening
        (at(8, 8, 0), at(8, 8)),
        (at(8, 12, 30), at(8, 8)),
        (at(8, 13, 0), at(8, 13)),
        (at(8, 23, 0), at(8, 19)),
    ],
)
def test_last_slot(now: datetime, slot: datetime) -> None:
    assert worker.last_slot(now) == slot


def test_last_slot_accepts_utc() -> None:
    utc_now = at(8, 13, 30).astimezone(datetime.now().astimezone().tzinfo)
    assert worker.last_slot(utc_now) == at(8, 13)


# --- catch-up ---------------------------------------------------------------------


@pytest.fixture
def clean(engine: Engine) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            s.execute(delete(Run))
            s.execute(text("DELETE FROM procrastinate_jobs"))
            s.execute(text("DELETE FROM procrastinate_workers"))
            s.commit()

    wipe()
    yield engine
    wipe()


def add_run(engine: Engine, trigger: str, started: datetime, status: str = "succeeded") -> None:
    with Session(engine) as s:
        s.add(Run(trigger=trigger, started_at=started, status=status))
        s.commit()


def test_catch_up_when_never_run(clean: Engine) -> None:
    assert worker.needs_catch_up(clean, at(8, 15)) is True


def test_no_catch_up_inside_procrastinate_grace_window(clean: Engine) -> None:
    assert worker.needs_catch_up(clean, at(8, 13, 5)) is False


def test_no_catch_up_when_slot_already_ran(clean: Engine) -> None:
    add_run(clean, "scheduled", at(8, 13, 0))
    assert worker.needs_catch_up(clean, at(8, 18)) is False


def test_earlier_run_does_not_cover_a_later_slot(clean: Engine) -> None:
    add_run(clean, "scheduled", at(8, 8, 0))
    assert worker.needs_catch_up(clean, at(8, 18)) is True


def test_previous_catch_up_covers_the_slot(clean: Engine) -> None:
    add_run(clean, "catch_up", at(8, 14, 0))
    assert worker.needs_catch_up(clean, at(8, 18)) is False


def test_manual_runs_do_not_count(clean: Engine) -> None:
    add_run(clean, "manual", at(8, 14, 0))
    assert worker.needs_catch_up(clean, at(8, 18)) is True


def test_queued_ingest_job_blocks_catch_up(clean: Engine) -> None:
    with Session(clean) as s:
        s.execute(
            text(
                "INSERT INTO procrastinate_jobs (queue_name, task_name, lock, queueing_lock, "
                "args, status) VALUES ('default', 'ingest.scheduled', NULL, NULL, '{}', 'todo')"
            )
        )
        s.commit()
    assert worker.needs_catch_up(clean, at(8, 18)) is False


# --- interrupted runs (JOB-65) ----------------------------------------------------


def run_status(engine: Engine, run_id: int) -> tuple[str, bool]:
    with Session(engine) as s:
        run = s.get_one(Run, run_id)
        return run.status, run.finished_at is not None


def test_only_runs_whose_process_is_gone_are_failed(clean: Engine) -> None:
    with clean.connect() as alive:
        alive.detach()
        live = start_run(clean, "manual", alive)
        dead = start_run(clean, "catch_up")
        assert fail_interrupted_runs(clean) == [dead]
        assert run_status(clean, dead) == ("failed", True)
        assert run_status(clean, live) == ("running", False)
        pid = alive.scalar(text("SELECT pg_backend_pid()"))
        with clean.connect() as other:  # what Postgres does when the process dies
            other.execute(text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid})
        assert fail_interrupted_runs(clean) == [live]
        alive.invalidate()
    assert fail_interrupted_runs(clean) == []


async def test_a_run_is_alive_from_start_to_finish(clean: Engine) -> None:
    with Session(clean) as s:
        s.execute(delete(Company))
        s.commit()
    sync(clean, [Entry(name="Acme", board_slug="acme", ats="greenhouse")])
    during: list[list[int]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        during.append(fail_interrupted_runs(clean))
        return httpx.Response(200, json={"jobs": []})

    client = PoliteClient(
        user_agent="jobops-test",
        rate_overrides={"greenhouse": 1000},
        transport=httpx.MockTransport(handler),
    )
    run_id, _ = await run_pipeline(clean, ["greenhouse"], "manual", client)
    assert during == [[]]
    assert run_status(clean, run_id) == ("succeeded", True)
    with Session(clean) as s:
        held = s.scalar(
            text("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND objid = :id"),
            {"id": run_id},
        )
    assert held == 0


def test_a_failed_run_is_caught_up_but_not_forever(clean: Engine) -> None:
    for attempt in range(worker.MAX_RUNS_PER_SLOT):
        assert worker.needs_catch_up(clean, at(8, 18)) is True, attempt
        add_run(clean, "catch_up", at(8, 14, attempt), status="failed")
    assert worker.needs_catch_up(clean, at(8, 18)) is False
    assert worker.needs_catch_up(clean, at(8, 20)) is True  # the next slot starts afresh


def test_a_run_in_progress_covers_the_slot(clean: Engine) -> None:
    add_run(clean, "scheduled", at(8, 13), status="running")
    assert worker.needs_catch_up(clean, at(8, 18)) is False


def test_a_run_that_failed_minutes_after_its_slot_is_caught_up(clean: Engine) -> None:
    add_run(clean, "scheduled", at(8, 13), status="failed")  # Procrastinate will not repeat it
    assert worker.needs_catch_up(clean, at(8, 13, 5)) is True


def test_a_restart_after_a_kill_recovers_and_catches_up(
    clean: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "engine", lambda: clean)
    run_id = start_run(clean, "catch_up")
    with Session(clean) as s:
        s.get_one(Run, run_id).started_at = at(8, 14)
        for seconds in (120, 0):  # a killed worker and one that is alive
            s.execute(
                text(
                    "WITH w AS (INSERT INTO procrastinate_workers (last_heartbeat) "
                    "VALUES (now() - make_interval(secs => :age)) RETURNING id) "
                    "INSERT INTO procrastinate_jobs (queue_name, task_name, args, status, "
                    "worker_id) SELECT 'default', 'ingest.catch_up', '{}', 'doing', id FROM w"
                ),
                {"age": seconds},
            )
        s.commit()
    url = clean.url.set(drivername="postgresql").render_as_string(hide_password=False)

    async def start() -> bool:
        with worker.app.replace_connector(PsycopgConnector(conninfo=url)):
            async with worker.app.open_async():
                await worker.recover()
                return await worker.maybe_catch_up(at(8, 18))

    # psycopg's async mode does not work with the default event loop on Windows.
    assert asyncio.run(start(), loop_factory=asyncio.SelectorEventLoop) is True
    assert run_status(clean, run_id) == ("failed", True)
    with Session(clean) as s:
        jobs = s.scalars(text("SELECT status::text FROM procrastinate_jobs ORDER BY id")).all()
    assert jobs == ["failed", "doing", "todo"]


async def test_exactly_one_catch_up_is_queued(
    clean: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "engine", lambda: clean)
    connector = InMemoryConnector()
    with worker.app.replace_connector(connector):
        # Missed several slots; the worker restarts twice before the job runs.
        results = [await worker.maybe_catch_up(at(9, 18)) for _ in range(3)]
    assert results == [True, False, False]
    queued = [j for j in connector.jobs.values() if j["task_name"] == "ingest.catch_up"]
    assert len(queued) == 1
    assert queued[0]["queueing_lock"] == worker.QUEUEING_LOCK


async def test_catch_up_can_be_turned_off(clean: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(worker, "engine", lambda: clean)
    monkeypatch.setenv("JOBOPS_CATCH_UP", "false")
    get_settings.cache_clear()
    connector = InMemoryConnector()
    try:
        with worker.app.replace_connector(connector):
            assert await worker.maybe_catch_up(at(9, 18)) is False
    finally:
        get_settings.cache_clear()
    assert not connector.jobs


async def test_tasks_run_the_pipeline_with_the_right_trigger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def fake_pipeline(_engine: object, trigger: str) -> tuple[int, object]:
        calls.append(trigger)
        return 42, None

    monkeypatch.setattr(worker, "run_pipeline", fake_pipeline)
    monkeypatch.setattr(worker, "engine", lambda: None)
    assert await worker.scheduled_ingest(timestamp=int(at(8, 8).timestamp())) == 42
    assert await worker.catch_up_ingest() == 42
    assert calls == ["scheduled", "catch_up"]


# --- tracing ----------------------------------------------------------------------


async def test_one_trace_per_run(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(jobops.ingest, "tracer", provider.get_tracer("test"))
    monkeypatch.setattr(jobops.sources.base, "tracer", provider.get_tracer("test"))

    with Session(engine) as s:
        s.execute(delete(Company))
        s.commit()
    sync(
        engine,
        [
            Entry(name="Acme", board_slug="acme", ats="greenhouse"),
            Entry(name="Beta", board_slug="beta", ats="lever"),
        ],
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if "greenhouse" in request.url.host:
            return httpx.Response(200, json={"jobs": []})
        return httpx.Response(200, json=[])

    client = PoliteClient(
        user_agent="jobops-test",
        rate_overrides={"greenhouse": 1000, "lever": 1000},
        transport=httpx.MockTransport(handler),
    )
    run_id, _ = await run_pipeline(engine, ["greenhouse", "lever"], "scheduled", client)

    spans = exporter.get_finished_spans()
    [root] = [s for s in spans if s.name == "ingest run"]
    assert root.parent is None
    assert root.attributes is not None
    assert root.attributes["jobops.run_id"] == run_id
    assert root.attributes["jobops.status"] == "succeeded"
    assert root.context is not None
    assert {s.context.trace_id for s in spans if s.context} == {root.context.trace_id}
    assert sorted(s.name for s in spans if s.parent) == [
        "source greenhouse",
        "source lever",
        "store postings",
    ]


# --- cleanup on start (JOB-68) ---------------------------------------------------------


def add_cleanup(
    db: Engine, status: str, succeeded_at: datetime | None = None, task: str = "retention.purge"
) -> None:
    with Session(db) as s:
        job_id = s.scalar(
            text(
                "INSERT INTO procrastinate_jobs (queue_name, task_name, args, status, "
                "queueing_lock) VALUES ('default', :task, '{}', "
                "CAST(:status AS procrastinate_job_status), NULL) RETURNING id"
            ),
            {"status": status, "task": task},
        )
        if succeeded_at is not None:
            s.execute(
                text(
                    "INSERT INTO procrastinate_events (job_id, type, at) "
                    "VALUES (:job, 'succeeded', :at)"
                ),
                {"job": job_id, "at": succeeded_at},
            )
        s.commit()


def test_cleanup_when_it_never_ran(clean: Engine) -> None:
    assert worker.needs_cleanup(clean, at(9, 10))


@pytest.mark.parametrize("task", worker.CLEANUP_TASKS)
def test_no_cleanup_within_a_day_of_the_last(clean: Engine, task: str) -> None:
    add_cleanup(clean, "succeeded", at(8, 11), task)
    assert not worker.needs_cleanup(clean, at(9, 10, 59))
    assert worker.needs_cleanup(clean, at(9, 11))


def test_a_failed_cleanup_does_not_count(clean: Engine) -> None:
    add_cleanup(clean, "succeeded", at(7, 3))
    add_cleanup(clean, "failed")
    assert worker.needs_cleanup(clean, at(9, 10))


@pytest.mark.parametrize("status", ["todo", "doing"])
@pytest.mark.parametrize("task", worker.CLEANUP_TASKS)
def test_no_second_cleanup_while_one_waits_or_runs(clean: Engine, status: str, task: str) -> None:
    add_cleanup(clean, status, task=task)
    assert not worker.needs_cleanup(clean, at(9, 10))


async def test_exactly_one_cleanup_is_queued(
    clean: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(worker, "engine", lambda: clean)
    connector = InMemoryConnector()
    with worker.app.replace_connector(connector):
        results = [await worker.maybe_clean_up(at(9, 10)) for _ in range(3)]
    assert results == [True, False, False]  # the queueing lock refuses the others
    jobs = list(connector.jobs.values())
    assert [(j["task_name"], j["queueing_lock"]) for j in jobs] == [
        ("retention.catch_up", "retention")  # shared with the 03:00 run
    ]


async def test_the_catch_up_cleanup_purges(monkeypatch: pytest.MonkeyPatch) -> None:
    from jobops import retention

    def fake_purge(_engine: object) -> retention.RetentionReport:
        return retention.RetentionReport(at(9, 3), postings=1, raw_fetches=2, kept_tracked=0)

    monkeypatch.setattr(retention, "purge", fake_purge)
    monkeypatch.setattr(worker, "engine", lambda: "engine")
    assert await worker.catch_up_retention() == 3


# --- checks while running (JOB-77) ------------------------------------------------------


def add_event(db: Engine, task: str, kind: str, when: datetime, status: str = "failed") -> None:
    with Session(db) as s:
        s.execute(
            text(
                "WITH j AS (INSERT INTO procrastinate_jobs (queue_name, task_name, args, status)"
                " VALUES ('default', :task, '{}', CAST(:status AS procrastinate_job_status))"
                " RETURNING id) INSERT INTO procrastinate_events (job_id, type, at)"
                " SELECT id, CAST(:kind AS procrastinate_job_event_type), :at FROM j"
            ),
            {"task": task, "status": status, "kind": kind, "at": when},
        )
        # A trigger adds events stamped with the real time; keep only the one under test.
        s.execute(text("DELETE FROM procrastinate_events WHERE at <> :at"), {"at": when})
        s.commit()


async def checked(db: Engine, monkeypatch: pytest.MonkeyPatch, *times: datetime) -> list[str]:
    """The tasks queued by checking at these times."""
    monkeypatch.setattr(worker, "engine", lambda: db)
    connector = InMemoryConnector()
    with worker.app.replace_connector(connector):
        for now in times:
            await worker.check_missed(now)
    return sorted(j["task_name"] for j in connector.jobs.values())


async def test_a_worker_that_slept_catches_up_once(
    clean: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_run(clean, "catch_up", at(19, 13, 24))
    add_cleanup(clean, "succeeded", at(19, 9, 22))
    with Session(clean) as s:  # the trigger's own events carry the real time
        s.execute(text("DELETE FROM procrastinate_events WHERE type <> 'succeeded'"))
        s.commit()
    # Awake, nothing missed yet; then the computer sleeps through 19:00, 03:00 and 08:00.
    assert await checked(clean, monkeypatch, at(19, 14), at(19, 18, 59)) == []
    woke = [at(20, 9, 30), at(20, 9, 31), at(20, 9, 32)]
    assert await checked(clean, monkeypatch, *woke) == ["ingest.catch_up", "retention.catch_up"]


@pytest.mark.parametrize(
    ("kind", "status"), [("deferred", "todo"), ("started", "doing"), ("failed", "failed")]
)
async def test_the_check_leaves_a_recent_attempt_alone(
    clean: Engine, monkeypatch: pytest.MonkeyPatch, kind: str, status: str
) -> None:
    add_event(clean, "ingest.catch_up", kind, at(20, 9, 30), status)
    assert "ingest.catch_up" not in await checked(clean, monkeypatch, at(20, 9, 31))
    if status != "todo":  # later it may try again; needs_catch_up limits how often
        assert "ingest.catch_up" in await checked(clean, monkeypatch, at(20, 9, 41))


async def test_a_failing_cleanup_is_tried_hourly(
    clean: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_run(clean, "scheduled", at(20, 8))
    add_event(clean, "retention.catch_up", "failed", at(20, 9, 30))
    assert await checked(clean, monkeypatch, at(20, 10, 29)) == []
    assert await checked(clean, monkeypatch, at(20, 10, 31)) == ["retention.catch_up"]


async def test_the_check_respects_catch_up_off(
    clean: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JOBOPS_CATCH_UP", "false")
    get_settings.cache_clear()
    try:
        assert await checked(clean, monkeypatch, at(20, 9, 30)) == ["retention.catch_up"]
    finally:
        get_settings.cache_clear()


async def test_an_error_does_not_stop_the_checks(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[int] = []
    twice = asyncio.Event()

    async def check() -> None:
        calls.append(1)
        if len(calls) == 1:
            raise OSError("the database is not ready")
        twice.set()

    monkeypatch.setattr(worker, "check_missed", check)
    task = asyncio.create_task(worker.watch_clock(every=0.01))
    await asyncio.wait_for(twice.wait(), 5)
    task.cancel()
    assert "the check for missed runs failed" in caplog.text


def test_giving_up_on_a_slot_is_logged_once(
    clean: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    for minute in range(worker.MAX_RUNS_PER_SLOT):
        add_run(clean, "catch_up", at(21, 14, minute), status="failed")
    for minute in (30, 31, 32):
        assert worker.needs_catch_up(clean, at(21, 14, minute)) is False
    assert caplog.text.count("not catching up") == 1
