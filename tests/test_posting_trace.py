"""Telemetry from fetch to agent score (JOB-54): traces, metrics and log fields."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops import ingest, posting_trace
from jobops.db.models import Company, Posting, Profile, Run
from jobops.ingest import run_pipeline
from jobops.llm import Author
from jobops.manual import JobForm, add_job
from jobops.posting_trace import PostingIds, trace_ids
from jobops.profiles import sync_profiles
from jobops.scoring.agent import ScoreJob, ScoreResult
from jobops.scoring.backlog import count_scored
from jobops.sources import PoliteClient
from jobops.sources import base as sources_base
from jobops.telemetry import ContextFilter, JsonFormatter, log_context
from jobops.watchlist import Entry, sync

pytestmark = pytest.mark.anyio

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
RATING = {"rating": 80, "note": "fits"}
SCORE: dict[str, Any] = {
    "role_fit": RATING,
    "skills": RATING,
    "experience": RATING,
    "location": RATING,
    "why": "Close to the target.",
    "matched_skills": ["Python"],
    "missing_skills": [],
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def db(engine: Engine) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            for table in (Posting, Profile, Run, Company):
                s.execute(delete(table))
            s.commit()

    wipe()
    sync_profiles(engine, [EXAMPLE])
    sync(
        engine,
        [
            Entry(name="Example Corp", board_slug="example", ats="greenhouse"),
            Entry(name="Broken Corp", board_slug="broken", ats="lever"),
        ],
    )
    yield engine
    wipe()


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider(id_generator=PostingIds())
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    for module in (ingest, posting_trace, sources_base):
        monkeypatch.setattr(module, "tracer", provider.get_tracer("test"))
    return exporter


@dataclass
class Board:
    """A fake Greenhouse board with one job, and a Lever board that always fails."""

    description: str = "Run Kubernetes."
    ids: list[int] = field(default_factory=lambda: [1])

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if "greenhouse" not in request.url.host:
            return httpx.Response(404)
        jobs = [
            {
                "id": i,
                "title": f"Site Reliability Engineer {i}",
                "absolute_url": f"https://boards.example.com/{i}",
                "location": {"name": "Hyderabad, India"},
                "content": self.description,
            }
            for i in self.ids
        ]
        return httpx.Response(200, json={"jobs": jobs})

    async def run(self, engine: Engine) -> int:
        client = PoliteClient(
            user_agent="jobops-test",
            rate_overrides={"greenhouse": 1000, "lever": 1000},
            transport=httpx.MockTransport(self.answer),
        )
        run_id, report = await run_pipeline(engine, ["greenhouse", "lever"], "scheduled", client)
        assert report.status == "partial"
        return run_id


def stored(engine: Engine) -> Posting:
    with Session(engine, expire_on_commit=False) as s:
        return s.scalars(select(Posting)).one()


def ids(span: ReadableSpan) -> tuple[int, int]:
    assert span.context
    return span.context.trace_id, span.context.span_id


def tree(spans: InMemorySpanExporter, posting: Posting) -> dict[str, str | None]:
    """The spans in a posting's trace, each with the name of its parent."""
    trace_id, _ = trace_ids(posting.fingerprint)
    own = [s for s in spans.get_finished_spans() if ids(s)[0] == trace_id]
    names = {ids(s)[1]: s.name for s in own}
    return {s.name: names.get(s.parent.span_id, "?") if s.parent else None for s in own}


def agent_score(engine: Engine, posting: Posting) -> None:
    job = ScoreJob(engine, "example", lambda: datetime.now(UTC))
    author = Author("test-agent", "test-model")
    job.save(str(posting.id), ScoreResult.model_validate(SCORE), author)


async def test_a_posting_has_one_trace_from_fetch_to_agent_score(
    db: Engine, spans: InMemorySpanExporter
) -> None:
    run_id = await Board().run(db)
    posting = stored(db)
    first = {"posting": None, "fetch": "posting", "store": "posting", "prescore": "posting"}
    assert tree(spans, posting) == first

    agent_score(db, posting)  # later, and in another process
    assert tree(spans, posting) == first | {"agent score": "posting"}

    everything = {s.name: s for s in spans.get_finished_spans()}
    root, run = everything["posting"], everything["ingest run"]
    assert root.attributes is not None
    assert root.attributes["jobops.run_id"] == run_id
    assert root.attributes["jobops.posting_id"] == posting.id
    assert [(li.context.trace_id, li.context.span_id) for li in root.links] == [ids(run)]
    steps = [everything[n] for n in ("fetch", "store", "prescore")]
    times = [t for s in steps for t in (s.start_time or 0, s.end_time or 0)]
    assert times == sorted(times)
    assert (root.start_time, root.end_time) == (times[0], times[-1])


async def test_only_a_change_adds_spans(db: Engine, spans: InMemorySpanExporter) -> None:
    board = Board()
    await board.run(db)
    spans.clear()
    await board.run(db)
    assert tree(spans, stored(db)) == {}

    board.description = "Run Kubernetes and write Python every day."
    await board.run(db)
    assert tree(spans, stored(db)) == {
        "posting updated": "?",  # its first span came with the first run
        "fetch": "posting updated",
        "store": "posting updated",
        "prescore": "posting updated",
    }


async def test_a_failed_pre_score_shows_in_the_trace(
    db: Engine, spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_: object) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr("jobops.scoring.prescore.score_stale", broken)
    await Board().run(db)
    status = {s.name: s.status.status_code for s in spans.get_finished_spans()}
    assert (status["store"], status["prescore"]) == (StatusCode.UNSET, StatusCode.ERROR)


def test_a_job_added_by_hand_is_traced_too(db: Engine, spans: InMemorySpanExporter) -> None:
    form = JobForm(title="SRE", company="Example Corp", description="Run Kubernetes.")
    add_job(db, form, datetime.now(UTC), 1)
    assert tree(spans, stored(db)) == {"posting": None, "store": "posting", "prescore": "posting"}


# --- metrics ---------------------------------------------------------------------------


@pytest.fixture
def metric(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """Reads a metric as {label values: number}."""
    reader = InMemoryMetricReader()
    provider = MeterProvider([reader])
    meter = provider.get_meter("test")
    for name in ("fetched_postings", "new_postings", "source_errors"):
        monkeypatch.setattr(ingest, name, meter.create_counter(name))
    monkeypatch.setattr(ingest, "run_duration", meter.create_histogram("run_duration"))

    def read(name: str) -> dict[tuple[object, ...], float]:
        data: Any = reader.get_metrics_data()
        found: dict[tuple[object, ...], float] = {}
        for metric in data.resource_metrics[0].scope_metrics[0].metrics:
            for p in metric.data.data_points if metric.name == name else ():
                found[tuple(p.attributes.values())] = getattr(p, "value", getattr(p, "count", 0))
        return found

    yield read
    provider.shutdown()


async def test_a_run_counts_what_each_source_gave(db: Engine, metric: Any) -> None:
    board = Board(ids=[1, 2])
    ingest.start_counters()
    zeros = metric("new_postings")
    assert zeros[("greenhouse", "india")] == zeros[("lever", "us")] == 0

    await board.run(db)
    await board.run(db)
    assert metric("fetched_postings")[("greenhouse", "india")] == 4
    assert metric("new_postings")[("greenhouse", "india")] == 2
    assert sum(metric("fetched_postings").values()) == 4
    assert metric("source_errors")[("greenhouse",)] == 0
    assert metric("source_errors")[("lever",)] == 2
    assert metric("run_duration") == {("scheduled", "partial", "india"): 2}


async def test_a_run_that_crashes_still_has_a_duration(
    db: Engine, metric: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object) -> None:
        raise RuntimeError("database gone")

    monkeypatch.setattr(ingest, "store_run_postings", broken)
    with pytest.raises(RuntimeError):
        await Board().run(db)
    assert metric("run_duration") == {("scheduled", "failed", "india"): 1}


async def test_agent_scores_are_counted_per_profile(db: Engine) -> None:
    assert count_scored(db) == {"example": 0}
    await Board().run(db)
    agent_score(db, stored(db))
    assert count_scored(db) == {"example": 1}


# --- logs ------------------------------------------------------------------------------


@pytest.fixture
def lines() -> Iterator[list[dict[str, Any]]]:
    """Every log line of the test, as the JSON that goes to stdout."""
    found: list[dict[str, Any]] = []

    class Collect(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            found.append(json.loads(self.format(record)))

    handler = Collect()
    handler.setFormatter(JsonFormatter())
    handler.addFilter(ContextFilter())
    logger = logging.getLogger("jobops")
    level = logger.level
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    yield found
    logger.removeHandler(handler)
    logger.setLevel(level)


async def test_lines_carry_the_run_and_the_posting(
    db: Engine, spans: InMemorySpanExporter, lines: list[dict[str, Any]]
) -> None:
    run_id = await Board().run(db)
    posting = stored(db)
    assert len(lines) > 4
    assert {line.get("run_id") for line in lines} == {run_id}

    [about] = [line for line in lines if line.get("posting_id") == posting.id]
    assert about["message"] == f"posting {posting.id} from greenhouse: new"
    assert int(about["trace_id"], 16) == trace_ids(posting.fingerprint)[0]

    lines.clear()
    agent_score(db, posting)
    assert [(li["posting_id"], "run_id" in li) for li in lines] == [(posting.id, False)]
    assert int(lines[0]["trace_id"], 16) == trace_ids(posting.fingerprint)[0]


def test_log_fields_nest_and_a_lines_own_field_wins(lines: list[dict[str, Any]]) -> None:
    log = logging.getLogger("jobops.test")
    with log_context(run_id=1):
        with log_context(posting_id=2):
            log.info("both")
        log.info("own", extra={"run_id": 9})
    log.info("none")
    fields = [(li.get("run_id"), li.get("posting_id")) for li in lines]
    assert fields == [(1, 2), (9, None), (None, None)]
