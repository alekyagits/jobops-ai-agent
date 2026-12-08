"""Greenhouse adapter: public job board JSON, no key needed (JOB-19)."""

from __future__ import annotations

import html
import logging
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ValidationError

from jobops.sources.base import CompanyTarget, SourceAdapter, SourcePosting
from jobops.sources.http import PoliteClient

log = logging.getLogger(__name__)

API = "https://boards-api.greenhouse.io/v1/boards"


class GreenhouseAdapter(SourceAdapter):
    """Greenhouse Job Board API (public, read-only, no authentication).

    Endpoints:
        GET https://boards-api.greenhouse.io/v1/boards/{board_slug}/jobs?content=true

    Confirmed 2026-12-08. Returns ``{"jobs": [...], "meta": {"total": N}}`` with every
    open job in one response (no pagination). ``content=true`` adds the description
    (HTML, entity-escaped), departments and offices. An unknown board answers 404
    ``{"status": 404, "error": "Job not found"}``.

    Fields used per job: ``id``, ``title``, ``absolute_url``, ``location.name``,
    ``offices[].location``, ``departments[].name``, ``first_published``,
    ``updated_at``, ``content``.
    """

    name = "greenhouse"
    default_rate_per_second = 1.0

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        response = await client.get(self.name, f"{API}/{company.board_slug}/jobs", content="true")
        return self.parse(company, response.json())

    def parse(self, company: CompanyTarget, data: Any) -> list[SourcePosting]:
        """Turn a board response into postings. Also used to replay stored raw bodies."""
        try:
            board = _Board.model_validate(data)
        except ValidationError as exc:
            raise ValueError(f"Greenhouse response has no 'jobs' list: {exc}") from exc
        postings: list[SourcePosting] = []
        for raw in board.jobs:
            try:
                job = _Job.model_validate(raw)
            except ValidationError:
                log.warning("greenhouse %s: skipping malformed job %r", company.name, raw)
                continue
            if job.title.strip():
                postings.append(self._posting(company, job, raw))
        return postings

    def _posting(self, company: CompanyTarget, job: _Job, raw: dict[str, Any]) -> SourcePosting:
        locations: list[str] = []
        candidates = [job.location.name if job.location else None]
        candidates += [o.location for o in job.offices or []]
        for name in candidates:
            if name and name.strip() and name.strip() not in locations:
                locations.append(name.strip())
        return SourcePosting(
            source=self.name,
            external_id=str(job.id),
            title=job.title.strip(),
            company=company.name,
            url=job.absolute_url or "",
            locations=tuple(locations),
            posted_at=_parse_time(job.first_published) or _parse_time(job.updated_at),
            updated_at=_parse_time(job.updated_at),
            departments=tuple(d.name for d in job.departments or [] if d.name),
            description_html=html.unescape(job.content) if job.content else None,
            raw=raw,
        )


class _Named(BaseModel):
    name: str | None = None
    location: str | None = None


class _Job(BaseModel):
    """Just the fields we read; everything else stays in ``raw``."""

    id: int | str
    title: str
    absolute_url: str | None = None
    location: _Named | None = None
    offices: list[_Named] | None = None
    departments: list[_Named] | None = None
    first_published: str | None = None
    updated_at: str | None = None
    content: str | None = None


class _Board(BaseModel):
    jobs: list[dict[str, Any]]


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None
