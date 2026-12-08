"""Ashby adapter: public job-board JSON, no key needed (JOB-21)."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ValidationError

from jobops.sources.base import CompanyTarget, SourceAdapter, SourcePosting
from jobops.sources.http import PoliteClient

log = logging.getLogger(__name__)

API = "https://api.ashbyhq.com/posting-api/job-board"


class AshbyAdapter(SourceAdapter):
    """Ashby Job Postings API (public, read-only, no authentication).

    Endpoints:
        GET https://api.ashbyhq.com/posting-api/job-board/{board_slug}

    Confirmed 2026-12-08. Returns ``{"apiVersion": "1", "jobs": [...]}`` with every
    listed job in one response (no pagination), descriptions included. An unknown
    board answers 404 ``Not Found``. ``api.ashbyhq.com/robots.txt`` answers 401, which
    RFC 9309 treats as "no rules", so the client allows it.

    Fields used per job: ``id``, ``title``, ``jobUrl``, ``location``,
    ``secondaryLocations[].location``, ``department``, ``team``, ``publishedAt``,
    ``descriptionHtml``, ``isListed`` (unlisted jobs are skipped), ``workplaceType`` and
    ``isRemote``. ``employmentType`` and ``address`` stay in ``raw``.
    """

    name = "ashby"
    default_rate_per_second = 1.0

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        response = await client.get(self.name, f"{API}/{company.board_slug}")
        return self.parse(company, response.json())

    def parse(self, company: CompanyTarget, data: Any) -> list[SourcePosting]:
        """Turn a board response into postings. Also used to replay stored raw bodies."""
        try:
            board = _Board.model_validate(data)
        except ValidationError as exc:
            raise ValueError(f"Ashby response has no 'jobs' list: {exc}") from exc
        postings: list[SourcePosting] = []
        for raw in board.jobs:
            try:
                job = _Job.model_validate(raw)
            except ValidationError:
                log.warning("ashby %s: skipping malformed job %r", company.name, raw)
                continue
            if job.title.strip() and job.isListed is not False:
                postings.append(self._posting(company, job, raw))
        return postings

    def _posting(self, company: CompanyTarget, job: _Job, raw: dict[str, Any]) -> SourcePosting:
        locations: list[str] = []
        for name in [job.location, *(s.location for s in job.secondaryLocations or [])]:
            if name and name.strip() and name.strip() not in locations:
                locations.append(name.strip())
        departments = tuple(dict.fromkeys(d for d in (job.department, job.team) if d))
        return SourcePosting(
            source=self.name,
            external_id=job.id,
            title=job.title.strip(),
            company=company.name,
            url=job.jobUrl or "",
            locations=tuple(locations),
            posted_at=_parse_time(job.publishedAt),
            departments=departments,
            workplace_type=_workplace(job),
            description_html=job.descriptionHtml or None,
            raw=raw,
        )


def _workplace(job: _Job) -> str | None:
    """``workplaceType`` (OnSite, Hybrid, Remote) wins; ``isRemote`` alone means remote."""
    if job.workplaceType:
        return job.workplaceType.lower()
    return "remote" if job.isRemote else None


class _Secondary(BaseModel):
    location: str | None = None


class _Job(BaseModel):
    """Just the fields we read; everything else stays in ``raw``. Ashby uses camelCase."""

    id: str
    title: str
    jobUrl: str | None = None
    location: str | None = None
    secondaryLocations: list[_Secondary] | None = None
    department: str | None = None
    team: str | None = None
    publishedAt: str | None = None
    descriptionHtml: str | None = None
    isListed: bool | None = None
    workplaceType: str | None = None
    isRemote: bool | None = None


class _Board(BaseModel):
    jobs: list[dict[str, Any]]


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None
