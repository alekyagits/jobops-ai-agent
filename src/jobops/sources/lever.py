"""Lever adapter: public postings JSON, no key needed (JOB-20)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, TypeAdapter, ValidationError

from jobops.sources.base import CompanyTarget, SourceAdapter, SourcePosting
from jobops.sources.http import PoliteClient

log = logging.getLogger(__name__)

API = "https://api.lever.co/v0/postings"
PAGE_SIZE = 100
MAX_PAGES = 50  # 5000 postings per company is far beyond any board we watch


class LeverAdapter(SourceAdapter):
    """Lever Postings API (public, read-only, no authentication).

    Endpoints:
        GET https://api.lever.co/v0/postings/{board_slug}?mode=json&limit=100&skip={n}

    Confirmed 2026-12-08. Returns a JSON list of published postings. ``limit`` and
    ``skip`` page through large boards; we stop when a page comes back short. An
    unknown board answers 404 ``{"ok": false, "error": "Document not found"}``.
    ``api.lever.co/robots.txt`` allows all paths with ``Crawl-delay: 1``, which the
    default rate of 1 request per second respects. Boards on Lever's EU instance
    (``api.eu.lever.co``) are not covered yet.

    Fields used per posting: ``id``, ``text`` (title), ``hostedUrl``,
    ``categories.location``, ``categories.allLocations``, ``categories.department``,
    ``categories.team``, ``createdAt`` (epoch milliseconds), ``description``,
    ``lists[].text``, ``lists[].content``, ``additional``, ``workplaceType``.
    """

    name = "lever"
    default_rate_per_second = 1.0

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        postings: list[SourcePosting] = []
        for page in range(MAX_PAGES):
            response = await client.get(
                self.name,
                f"{API}/{company.board_slug}",
                mode="json",
                limit=PAGE_SIZE,
                skip=page * PAGE_SIZE,
            )
            batch = response.json()
            postings += self.parse(company, batch)
            if not isinstance(batch, list) or len(batch) < PAGE_SIZE:  # pyright: ignore[reportUnknownArgumentType]
                return postings
        log.warning("lever %s: stopped after %d pages", company.name, MAX_PAGES)
        return postings

    def parse(self, company: CompanyTarget, data: Any) -> list[SourcePosting]:
        """Turn one page of postings into SourcePostings. Also used for replay."""
        try:
            items = _PAGE.validate_python(data)
        except ValidationError as exc:
            raise ValueError(f"Lever response is not a list of postings: {exc}") from exc
        postings: list[SourcePosting] = []
        for raw in items:
            try:
                job = _Posting.model_validate(raw)
            except ValidationError:
                log.warning("lever %s: skipping malformed posting %r", company.name, raw)
                continue
            if job.text.strip():
                postings.append(self._posting(company, job, raw))
        return postings

    def _posting(self, company: CompanyTarget, job: _Posting, raw: dict[str, Any]) -> SourcePosting:
        cats = job.categories or _Categories()
        locations: list[str] = []
        for name in [*(cats.allLocations or []), cats.location]:
            if name and name.strip() and name.strip() not in locations:
                locations.append(name.strip())
        departments = tuple(d for d in (cats.department, cats.team) if d)
        return SourcePosting(
            source=self.name,
            external_id=job.id,
            title=job.text.strip(),
            company=company.name,
            url=job.hostedUrl or "",
            locations=tuple(locations),
            posted_at=_from_millis(job.createdAt),
            departments=tuple(dict.fromkeys(departments)),
            workplace_type=_workplace(job.workplaceType),
            description_html=_description(job),
            raw=raw,
        )


def _workplace(value: str | None) -> str | None:
    value = (value or "").strip().lower()
    return None if value in ("", "unspecified") else value


def _description(job: _Posting) -> str | None:
    """Lever splits the description into an intro, titled lists and a closing note."""
    parts = [job.description or ""]
    for section in job.lists or []:
        if section.text:
            parts.append(f"<h3>{section.text}</h3>")
        if section.content:
            parts.append(f"<ul>{section.content}</ul>")
    parts.append(job.additional or "")
    html = "\n".join(p for p in parts if p)
    return html or None


def _from_millis(value: int | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromtimestamp(value / 1000, tz=UTC)


class _Categories(BaseModel):
    location: str | None = None
    allLocations: list[str] | None = None  # Lever field names are camelCase
    department: str | None = None
    team: str | None = None


class _Section(BaseModel):
    text: str | None = None
    content: str | None = None


class _Posting(BaseModel):
    """Just the fields we read; everything else stays in ``raw``."""

    id: str
    text: str
    hostedUrl: str | None = None
    categories: _Categories | None = None
    createdAt: int | None = None
    description: str | None = None
    lists: list[_Section] | None = None
    additional: str | None = None
    workplaceType: str | None = None  # onsite, hybrid, remote or unspecified


_PAGE: TypeAdapter[list[dict[str, Any]]] = TypeAdapter(list[dict[str, Any]])
