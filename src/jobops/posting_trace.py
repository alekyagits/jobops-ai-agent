"""One trace per posting, from fetch to agent score (JOB-54).

A run has its own trace. Its work is done in batches: one request returns many postings, and
they are stored and pre-scored together. So after a run, every posting it added or changed
gets spans here, in a trace of its own, with the times of the batches it was part of and a
link to the run. Postings a run only saw again get none: that would be the same thousand
traces three times a day.

The trace id comes from the posting's fingerprint. An agent may score it days later, in
another process, and its span still lands in the same trace.

    posting                first time seen
      fetch, store, prescore
      posting updated      each later change
        fetch, store, prescore
      agent score          each time
"""

from __future__ import annotations

import logging
import time
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.id_generator import RandomIdGenerator
from opentelemetry.trace import Link, NonRecordingSpan, Span, SpanContext, Status, StatusCode
from opentelemetry.util.types import AttributeValue

from jobops.telemetry import log_context

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

#: Postings between flushes. Spans wait in a queue of 2048 and are dropped when it is full.
FLUSH_EVERY = 300


@dataclass(frozen=True)
class Stage:
    """One step of the pipeline, with its times in nanoseconds since the epoch."""

    name: str
    start: int
    end: int
    ok: bool = True


@dataclass(frozen=True)
class Touched:
    """A posting that was stored as new or with changes."""

    posting_id: int
    fingerprint: str
    change: str  # new, updated or reposted
    source: str
    external_id: str


_root_ids: ContextVar[tuple[int, int] | None] = ContextVar("root_ids", default=None)


class PostingIds(RandomIdGenerator):
    """Random ids, except for the first span of a posting's trace."""

    def generate_trace_id(self) -> int:
        ids = _root_ids.get()
        return ids[0] if ids else super().generate_trace_id()

    def generate_span_id(self) -> int:
        ids = _root_ids.get()
        return ids[1] if ids else super().generate_span_id()

    def is_trace_id_random(self) -> bool:
        return _root_ids.get() is None


def trace_ids(fingerprint: str) -> tuple[int, int]:
    """The trace id of a posting and the id of its first span. A fingerprint is a SHA-256."""
    return int(fingerprint[:32], 16), int(fingerprint[32:48], 16)


def _inside(fingerprint: str) -> Context:
    """A context whose new spans are children of the posting's first span."""
    trace_id, span_id = trace_ids(fingerprint)
    sampled = trace.TraceFlags(trace.TraceFlags.SAMPLED)
    parent = SpanContext(trace_id, span_id, is_remote=True, trace_flags=sampled)
    return trace.set_span_in_context(NonRecordingSpan(parent), Context())


def _links() -> list[Link]:
    """A link to the run or request that is doing the work."""
    current = trace.get_current_span().get_span_context()
    return [Link(current)] if current.is_valid else []


def trace_postings(
    touched: Sequence[Touched],
    stages: Iterable[Stage],
    fetches: Mapping[tuple[str, str], Stage] | None = None,
    run_id: int | None = None,
) -> None:
    """Write the spans of postings that were just stored. ``stages`` are the steps they went
    through together; ``fetches`` has the request of each one, by source and external id."""
    shared = list(stages)
    for n, posting in enumerate(touched, start=1):
        fetch = (fetches or {}).get((posting.source, posting.external_id))
        _trace_posting(posting, [fetch, *shared] if fetch else shared, run_id)
        if n % FLUSH_EVERY == 0:
            provider = trace.get_tracer_provider()
            if isinstance(provider, TracerProvider):
                provider.force_flush()


def _trace_posting(posting: Touched, stages: Sequence[Stage], run_id: int | None) -> None:
    attributes: dict[str, AttributeValue] = {
        "jobops.posting_id": posting.posting_id,
        "jobops.source": posting.source,
        "jobops.change": posting.change,
    }
    if run_id is not None:
        attributes["jobops.run_id"] = run_id
    start = min((s.start for s in stages), default=time.time_ns())
    end = max((s.end for s in stages), default=start)
    if posting.change == "new":
        token = _root_ids.set(trace_ids(posting.fingerprint))
        try:
            span = tracer.start_span("posting", Context(), attributes=attributes, links=_links(),
                                     start_time=start)  # fmt: skip
        finally:
            _root_ids.reset(token)
    else:
        span = tracer.start_span("posting updated", _inside(posting.fingerprint),
                                 attributes=attributes, links=_links(),
                                 start_time=start)  # fmt: skip
    with trace.use_span(span, end_on_exit=False), log_context(posting_id=posting.posting_id):
        for stage in stages:
            child = tracer.start_span(stage.name, start_time=stage.start)
            if not stage.ok:
                child.set_status(Status(StatusCode.ERROR))
            child.end(stage.end)
        log.info("posting %d from %s: %s", posting.posting_id, posting.source, posting.change)
    span.end(end)


@contextmanager
def posting_span(name: str, posting_id: int, fingerprint: str) -> Generator[Span]:
    """A span for work on one posting, in the posting's trace. Logs inside carry its id."""
    with (
        tracer.start_as_current_span(
            name,
            _inside(fingerprint),
            attributes={"jobops.posting_id": posting_id},
            links=_links(),
        ) as span,
        log_context(posting_id=posting_id),
    ):
        yield span
