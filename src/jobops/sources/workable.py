"""Workable adapter: public careers-widget JSON, no key needed (JOB-23)."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import Any

from pydantic import BaseModel, TypeAdapter, ValidationError

from jobops.sources.base import CompanyTarget, ContractError, SourceAdapter, SourcePosting
from jobops.sources.http import PoliteClient

API = "https://apply.workable.com/api/v1/widget/accounts"


class WorkableAdapter(SourceAdapter):
    """Workable careers widget (public, read-only, no authentication).

    Endpoints:
        GET https://apply.workable.com/api/v1/widget/accounts/{board_slug}?details=true

    Confirmed 2026-12-19. Returns ``{"name", "description", "jobs": [...]}`` with every open
    job in one response (no pagination); ``details=true`` adds the descriptions. An unknown
    account answers 404 ``Not Found``. ``apply.workable.com/robots.txt`` allows all paths.

    A job open in several places is listed once per place, with the same ``shortcode``.
    ``parse`` merges those into one posting with all its locations.

    Fields used per job: ``shortcode``, ``title``, ``url``, ``locations[]`` (``city``,
    ``region``, ``country``, ``hidden``), ``telecommuting``, ``department``,
    ``published_on`` and ``description``. ``experience`` is a level such as "Mid-Senior
    level", not years, so it stays in ``raw``.

    The widget is not a documented API, so a job without one of these fields raises
    ``ContractError``: skipping jobs instead would make them look closed.
    """

    name = "workable"
    default_rate_per_second = 0.5

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        response = await client.get(self.name, f"{API}/{company.board_slug}", details="true")
        try:
            data = response.json()
        except ValueError as exc:
            raise ContractError(f"job list is not JSON: {exc}") from exc
        return self.parse(company, data)

    def parse(self, company: CompanyTarget, data: Any) -> list[SourcePosting]:
        """Turn a widget response into postings, one per job. Also used for replay."""
        try:
            items = _Board.model_validate(data).jobs
            jobs = _JOBS.validate_python(items)
        except ValidationError as exc:
            raise ContractError(_summary(exc)) from exc
        listed: dict[str, list[tuple[_Job, dict[str, Any]]]] = {}
        for job, raw in zip(jobs, items, strict=True):
            if job.title.strip():
                listed.setdefault(job.shortcode, []).append((job, raw))
        return [self._posting(company, entries) for entries in listed.values()]

    def _posting(
        self, company: CompanyTarget, entries: list[tuple[_Job, dict[str, Any]]]
    ) -> SourcePosting:
        job, raw = entries[0]
        places = [_place(loc) for other, _ in entries for loc in other.locations]
        return SourcePosting(
            source=self.name,
            external_id=job.shortcode,
            title=job.title.strip(),
            company=company.name,
            url=job.url,
            locations=tuple(dict.fromkeys(p for p in places if p)),
            posted_at=datetime.combine(job.published_on, time(), tzinfo=UTC),
            departments=(job.department.strip(),) if job.department else (),
            workplace_type="remote" if job.telecommuting else None,
            description_html=job.description or None,
            raw={**raw, "locations": [loc for _, other in entries for loc in other["locations"]]},
        )


def _place(loc: _Location) -> str:
    """``city, region, country``; just the country when the company hides the city."""
    parts = (None, None, loc.country) if loc.hidden else (loc.city, loc.region, loc.country)
    return ", ".join(dict.fromkeys(p.strip() for p in parts if p and p.strip()))


def _summary(exc: ValidationError) -> str:
    """Which fields broke and how often, without the posting content."""
    broken: dict[str, int] = {}
    for error in exc.errors(include_input=False, include_url=False):
        path = ".".join(str(p) for p in error["loc"] if isinstance(p, str)) or "job list"
        key = f"{path}: {error['msg']}"
        broken[key] = broken.get(key, 0) + 1
    return "; ".join(f"{key} (x{n})" for key, n in list(broken.items())[:5])


class _Location(BaseModel):
    country: str | None
    city: str | None = None
    region: str | None = None
    hidden: bool = False


class _Job(BaseModel):
    """The contract. A field without a default must be in every job."""

    shortcode: str
    title: str
    url: str
    locations: list[_Location]
    telecommuting: bool
    published_on: date
    description: str | None
    department: str | None = None


class _Board(BaseModel):
    jobs: list[dict[str, Any]]


_JOBS: TypeAdapter[list[_Job]] = TypeAdapter(list[_Job])
