"""The scoring backlog as a metric: open postings that wait for an agent score (JOB-44).

``jobops.score.backlog`` is a gauge per profile. Only the app reports it, so there is one
series per profile. Counting reads every open posting (about half a second for 1,200), so
the count is kept for five minutes.
"""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation
from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from jobops.db.models import Profile
from jobops.scoring.agent import ScoreJob

log = logging.getLogger(__name__)
MAX_AGE_S = 300.0


def count_backlog(engine: Engine, now: datetime | None = None) -> dict[str, int]:
    """Recent open postings without a current agent score, by profile."""
    at = now or datetime.now(UTC)
    with Session(engine) as s:
        slugs = s.scalars(select(Profile.slug).order_by(Profile.slug)).all()
    return {slug: len(ScoreJob(engine, slug, lambda: at).pending(sys.maxsize)) for slug in slugs}


def backlog_callback(
    engine: Engine,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Callable[[CallbackOptions], Iterable[Observation]]:
    counts: dict[str, int] = {}
    counted_at: float | None = None

    def observe(_: CallbackOptions) -> Iterable[Observation]:
        nonlocal counts, counted_at
        if counted_at is None or clock() - counted_at >= MAX_AGE_S:
            counted_at = clock()
            try:
                counts = count_backlog(engine, now())
            except (SQLAlchemyError, LookupError) as exc:  # database down, profile removed
                counts = {}  # no value is better than an old one
                log.warning("scoring backlog not counted: %s", type(exc).__name__)
        return [Observation(n, {"profile": slug}) for slug, n in counts.items()]

    return observe


def report_backlog(engine: Engine) -> None:
    metrics.get_meter(__name__).create_observable_gauge(
        "jobops.score.backlog",
        callbacks=[backlog_callback(engine)],
        unit="{posting}",
        description="Recent open postings without a current agent score, by profile",
    )
