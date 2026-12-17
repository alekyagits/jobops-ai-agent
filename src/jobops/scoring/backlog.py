"""How far agent scoring is, as metrics: gauges per profile (JOB-44, JOB-54).

``jobops.score.backlog`` counts the open postings that wait for an agent score, and
``jobops.score.agent_scored`` the postings that have one. Only the app reports them, so there
is one series per profile. Counting the backlog reads every open posting (about half a second
for 1,200), so the counts are kept for five minutes.
"""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation
from sqlalchemy import Engine, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from jobops.db.models import AgentScore, Profile
from jobops.scoring.agent import ScoreJob

log = logging.getLogger(__name__)
MAX_AGE_S = 300.0


def count_backlog(engine: Engine, now: datetime | None = None) -> dict[str, int]:
    """Recent open postings without a current agent score, by profile."""
    at = now or datetime.now(UTC)
    with Session(engine) as s:
        slugs = s.scalars(select(Profile.slug).order_by(Profile.slug)).all()
    return {slug: len(ScoreJob(engine, slug, lambda: at).pending(sys.maxsize)) for slug in slugs}


def count_scored(engine: Engine) -> dict[str, int]:
    """Stored postings with an agent score, by profile."""
    with Session(engine) as s:
        rows = s.execute(
            select(Profile.slug, func.count(AgentScore.id))
            .outerjoin(AgentScore, AgentScore.profile_id == Profile.id)
            .group_by(Profile.slug)
        )
        return {slug: n for slug, n in rows}


def backlog_callback(
    engine: Engine,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Callable[[CallbackOptions], Iterable[Observation]]:
    return _kept(lambda: count_backlog(engine, now()), clock)


def _kept(
    count: Callable[[], dict[str, int]], clock: Callable[[], float] = time.monotonic
) -> Callable[[CallbackOptions], Iterable[Observation]]:
    """A gauge callback that counts again only after ``MAX_AGE_S``."""
    counts: dict[str, int] = {}
    counted_at: float | None = None

    def observe(_: CallbackOptions) -> Iterable[Observation]:
        nonlocal counts, counted_at
        if counted_at is None or clock() - counted_at >= MAX_AGE_S:
            counted_at = clock()
            try:
                counts = count()
            except (SQLAlchemyError, LookupError) as exc:  # database down, profile removed
                counts = {}  # no value is better than an old one
                log.warning("scoring progress not counted: %s", type(exc).__name__)
        return [Observation(n, {"profile": slug}) for slug, n in counts.items()]

    return observe


def report_backlog(engine: Engine) -> None:
    meter = metrics.get_meter(__name__)
    meter.create_observable_gauge(
        "jobops.score.agent_scored",
        callbacks=[_kept(lambda: count_scored(engine))],
        unit="{posting}",
        description="Stored postings with an agent score, by profile",
    )
    meter.create_observable_gauge(
        "jobops.score.backlog",
        callbacks=[backlog_callback(engine)],
        unit="{posting}",
        description="Recent open postings without a current agent score, by profile",
    )
