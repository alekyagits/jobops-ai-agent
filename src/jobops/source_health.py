"""How the sources are doing over the last runs, as metrics for the alerts (JOB-56).

``jobops.source.failed_runs`` counts the latest runs in a row in which a source had an error,
and ``jobops.source.changed_boards`` the companies whose answer had an unexpected shape in the
source's latest run. Both are read from the ``run`` table, so a restart does not reset them,
and both go back to zero after a run without errors. Only the app reports them.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from opentelemetry import metrics
from opentelemetry.metrics import CallbackOptions, Observation
from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from jobops.db.models import Run
from jobops.sources import ADAPTERS

log = logging.getLogger(__name__)
#: Runs to look back. A source that failed in all of them reports this number.
RUNS = 30


@dataclass
class SourceHealth:
    failed_runs: int = 0
    changed_boards: int = 0


def source_health(engine: Engine) -> dict[str, SourceHealth]:
    """Health of every source that is switched on and has run, by name.

    A run says nothing about a source it did not include, such as a manual run of another
    source or a run that crashed before it had any counts."""
    ended = select(Run.counts).where(Run.finished_at.is_not(None))
    with Session(engine) as s:
        runs = s.scalars(ended.order_by(Run.id.desc()).limit(RUNS)).all()
    health: dict[str, SourceHealth] = {}
    for name, adapter in ADAPTERS.items():
        counts = [run[name] for run in runs if name in run]  # newest first
        if not counts or not adapter.enabled():
            continue
        health[name] = found = SourceHealth(changed_boards=counts[0].get("changed", 0))
        for c in counts:
            if not c["errors"]:
                break
            found.failed_runs += 1
    return health


def health_callback(
    engine: Engine, value: Callable[[SourceHealth], int]
) -> Callable[[CallbackOptions], Iterable[Observation]]:
    def observe(_: CallbackOptions) -> Iterable[Observation]:
        try:
            health = source_health(engine)
        except SQLAlchemyError as exc:  # database down
            log.warning("source health not read: %s", type(exc).__name__)
            return []
        return [Observation(value(h), {"source": name}) for name, h in health.items()]

    return observe


def report_source_health(engine: Engine) -> None:
    meter = metrics.get_meter(__name__)
    meter.create_observable_gauge(
        "jobops.source.failed_runs",
        callbacks=[health_callback(engine, lambda h: h.failed_runs)],
        unit="{run}",
        description="Latest runs in a row in which the source had an error",
    )
    meter.create_observable_gauge(
        "jobops.source.changed_boards",
        callbacks=[health_callback(engine, lambda h: h.changed_boards)],
        unit="{company}",
        description="Companies whose answer changed shape in the source's latest run",
    )
