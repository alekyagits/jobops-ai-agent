"""Run bookkeeping and raw response storage (R2.2).

Every response the PoliteClient gets, success or error, is written to ``raw_fetch``
*before* the adapter parses it. A parser that crashes later cannot lose the payload,
and a fixed parser can be replayed against past runs with ``raw_fetches_for``.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

import httpx2 as httpx
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from jobops.db.models import RawFetch, Run
from jobops.sources.base import RunReport, current_company

log = logging.getLogger(__name__)


def start_run(engine: Engine, trigger: str = "scheduled") -> int:
    """Insert a ``run`` row with status running and return its id."""
    with Session(engine) as s:
        run = Run(trigger=trigger)
        s.add(run)
        s.commit()
        return run.id


def finish_run(engine: Engine, run_id: int, report: RunReport) -> None:
    """Store the run's final status, counts per source and end time."""
    with Session(engine) as s:
        run = s.get_one(Run, run_id)
        run.status = report.status
        run.counts = report.counts
        run.finished_at = datetime.now(UTC)
        s.commit()


@dataclass
class RawFetchRecorder:
    """``PoliteClient.on_response`` hook that saves each response to ``raw_fetch``.

    The DB write runs in a worker thread so the event loop keeps serving the other
    sources. If the write fails, the error propagates and that fetch counts as failed:
    a response we could not store is not one we should parse.
    """

    engine: Engine
    run_id: int

    async def __call__(self, source: str, response: httpx.Response) -> None:
        company = current_company.get()
        row = RawFetch(
            run_id=self.run_id,
            company_id=company.company_id if company else None,
            source=source,
            url=str(response.url),
            status_code=response.status_code,
            content_type=response.headers.get("Content-Type"),
            body=response.text,
            body_sha256=hashlib.sha256(response.content).hexdigest(),
        )
        await asyncio.to_thread(self._save, row)

    def _save(self, row: RawFetch) -> None:
        with Session(self.engine) as s:
            s.add(row)
            s.commit()


def raw_fetches_for(engine: Engine, run_id: int, source: str | None = None) -> Sequence[RawFetch]:
    """Stored responses of one run, oldest first: the input for replaying a parser."""
    query = select(RawFetch).where(RawFetch.run_id == run_id).order_by(RawFetch.id)
    if source is not None:
        query = query.where(RawFetch.source == source)
    with Session(engine, expire_on_commit=False) as s:
        return s.scalars(query).all()
