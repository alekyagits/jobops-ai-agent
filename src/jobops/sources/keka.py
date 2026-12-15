"""Keka adapter: the JSON behind a company's public careers page (JOB-24)."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from pydantic import BaseModel, TypeAdapter, ValidationError

from jobops.sources.base import CompanyTarget, ContractError, SourceAdapter, SourcePosting
from jobops.sources.http import FetchError, PoliteClient

_GUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
#: The careers page names its tenant in the path it loads its content from.
TENANT = re.compile(rf"/ats/documents/({_GUID})/", re.IGNORECASE)
LISTING_PATH = "/careers/api/embedjobs/"


class KekaAdapter(SourceAdapter):
    """Keka careers portal (public, read-only, no authentication, **undocumented**).

    Endpoints:
        GET https://{board_slug}.keka.com/careers/
        GET https://{board_slug}.keka.com/careers/api/embedjobs/default/active/{tenant_id}

    Confirmed 2026-12-15. The careers page is read only for the tenant id, which the job
    list needs. The list is a JSON array with every active job (no pagination),
    descriptions included. A company without a public portal redirects to a
    ``403.html`` page that answers 200 and has no tenant id. ``robots.txt`` allows
    only ``/careers``, so the ``/ats`` files the page itself loads are never fetched.

    Keka promises nothing about this JSON, so it is checked against a contract: the fields
    ``id``, ``title``, ``description``, ``jobLocations[]`` and ``publishedOn`` must be there
    with the types below. One job that breaks it fails the whole company with a
    ``ContractError``: skipping jobs instead would make them look closed.

    Also used when present: ``departmentName`` and ``experience`` (free text, often
    without a unit, like ``5+``). ``skillNames``, ``salaryRange`` and ``jobType`` stay
    in ``raw``.
    """

    name = "keka"
    default_rate_per_second = 1.0

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        careers = f"{_site(company)}/careers/"
        page = await client.get(self.name, careers)
        tenant = TENANT.search(page.text)
        if tenant is None:
            if page.url.path.endswith("/403.html"):
                raise FetchError("no public careers page", url=careers, status_code=403)
            raise ContractError("careers page has no tenant id")
        response = await client.get(
            self.name, f"{_site(company)}{LISTING_PATH}default/active/{tenant[1]}"
        )
        try:
            data = response.json()
        except ValueError as exc:
            raise ContractError(f"job list is not JSON: {exc}") from exc
        return self.parse(company, data)

    def replays(self, url: str) -> bool:
        return LISTING_PATH in url  # the careers page holds no jobs

    def parse(self, company: CompanyTarget, data: Any) -> list[SourcePosting]:
        """Turn a job list into postings. Raises ContractError when its shape changed."""
        try:
            items = _ITEMS.validate_python(data)
            jobs = _JOBS.validate_python(data)
        except ValidationError as exc:
            raise ContractError(_summary(exc)) from exc
        return [
            self._posting(company, job, raw)
            for job, raw in zip(jobs, items, strict=True)
            if job.title.strip()
        ]

    def _posting(self, company: CompanyTarget, job: _Job, raw: dict[str, Any]) -> SourcePosting:
        places = [p for p in map(_place, job.jobLocations) if p]
        return SourcePosting(
            source=self.name,
            # Ids are short numbers; the slug keeps them unique if tenants ever overlap.
            external_id=f"{company.board_slug}-{job.id}",
            title=job.title.strip(),
            company=company.name,
            url=f"{_site(company)}/careers/jobdetails/{job.id}",
            locations=tuple(dict.fromkeys(places)),
            posted_at=job.publishedOn,
            departments=(job.departmentName.strip(),) if job.departmentName else (),
            experience=_experience(job.experience),
            description_html=job.description or None,
            raw=raw,
        )


def _site(company: CompanyTarget) -> str:
    return f"https://{company.board_slug}.keka.com"


def _place(loc: _Location) -> str | None:
    """``city, country``. A remote "office" has a made-up city (``Remote`` or ``.``)."""
    city = (loc.city or "").strip(" .")
    if "remote" in (loc.name or "").lower():
        city = "Remote"
    return ", ".join(p for p in (city or loc.name, loc.countryName) if p) or None


def _experience(value: str | None) -> str | None:
    """Keka's free text with the unit the parser needs: ``2--4`` -> ``2-4 years``."""
    text = re.sub(r"-{2,}", "-", (value or "").strip())
    if re.search(r"\d", text) and not re.search(r"year|yr|month", text, re.IGNORECASE):
        text += " years"
    return re.sub(r"(\d)(?=[a-z])", r"\1 ", text, flags=re.IGNORECASE) or None


def _summary(exc: ValidationError) -> str:
    """Which fields broke and how often, without the posting content."""
    broken: dict[str, int] = {}
    for error in exc.errors(include_input=False, include_url=False):
        path = ".".join(str(p) for p in error["loc"] if isinstance(p, str)) or "job list"
        key = f"{path}: {error['msg']}"
        broken[key] = broken.get(key, 0) + 1
    return "; ".join(f"{key} (x{n})" for key, n in list(broken.items())[:5])


class _Location(BaseModel):
    name: str | None
    city: str | None
    countryName: str | None  # Keka field names are camelCase


class _Job(BaseModel):
    """The contract. A field without a default must be in every job."""

    id: int
    title: str
    description: str | None
    jobLocations: list[_Location]
    publishedOn: datetime
    departmentName: str | None = None
    experience: str | None = None


_ITEMS: TypeAdapter[list[dict[str, Any]]] = TypeAdapter(list[dict[str, Any]])
_JOBS: TypeAdapter[list[_Job]] = TypeAdapter(list[_Job])
