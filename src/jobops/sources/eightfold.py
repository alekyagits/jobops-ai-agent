"""Eightfold adapter: the JSON behind a company's careers page (JOB-133)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, TypeAdapter, ValidationError

from jobops.sources.base import CompanyTarget, ContractError, SourcePosting
from jobops.sources.described import DescribedAdapter, broken_fields, split_slug
from jobops.sources.http import PoliteClient

PAGE = 10  # the most it returns, whatever ``num`` says
MOST_PAGES = 200
MODES = {"remote_local": "remote", "remote": "remote", "hybrid": "hybrid", "onsite": "onsite"}


class EightfoldAdapter(DescribedAdapter):
    """Eightfold careers site (public, read-only, no authentication, **undocumented**).

    Endpoints:
        GET https://{host}/api/apply/v2/jobs?domain={domain}&start={n}&num=10&sort_by=new
        GET https://{host}/api/apply/v2/jobs/{id}?domain={domain}

    ``board_slug`` is ``host/domain``, such as ``explore.jobs.netflix.net/netflix.com``.
    Confirmed 2026-12-26 with Netflix, whose ``robots.txt`` allows both. The list is
    ``{"positions": [...], "count": n}`` in pages of 10, with empty descriptions; the second
    address has the description of one job.

    Eightfold promises nothing about this JSON, so a job without one of the fields below
    raises ``ContractError``: ``id``, ``name``, ``locations[]``, ``t_create`` and
    ``canonicalPositionUrl``. ``department`` and ``work_location_option`` are used if present.
    """

    name = "eightfold"
    default_rate_per_second = 1.0

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        host, domain = split_slug(company)
        found: dict[str, SourcePosting] = {}
        for page in range(MOST_PAGES):
            start = page * PAGE
            response = await client.get(
                self.name,
                f"https://{host}/api/apply/v2/jobs",
                domain=domain,
                start=start,
                num=PAGE,
                sort_by="new",
            )
            board = _board(_json(response))
            found.update((p.external_id, p) for p in self._postings(company, board))
            if start + PAGE >= board.count:
                return await self.described(client, company, list(found.values()))
            if not board.positions:
                raise ContractError(f"the list ends at {start} of {board.count} jobs")
        raise ContractError(f"more than {MOST_PAGES} pages")

    async def description(
        self, client: PoliteClient, company: CompanyTarget, posting: SourcePosting
    ) -> str | None:
        host, domain = split_slug(company)
        response = await client.get(
            self.name, f"https://{host}/api/apply/v2/jobs/{posting.external_id}", domain=domain
        )
        try:
            return _Detail.model_validate(_json(response)).job_description or None
        except ValidationError as exc:
            raise ContractError(broken_fields(exc)) from exc

    def parse(self, company: CompanyTarget, data: Any) -> list[SourcePosting]:
        """Turn one page into postings. Raises ContractError when its shape changed."""
        return self._postings(company, _board(data))

    def _postings(self, company: CompanyTarget, board: _Board) -> list[SourcePosting]:
        try:
            jobs = _JOBS.validate_python(board.positions)
        except ValidationError as exc:
            raise ContractError(broken_fields(exc)) from exc
        return [
            SourcePosting(
                source=self.name,
                external_id=str(job.id),
                title=job.name.strip(),
                company=company.name,
                url=job.canonicalPositionUrl,
                locations=tuple(dict.fromkeys(filter(None, map(_place, job.locations)))),
                posted_at=datetime.fromtimestamp(job.t_create, UTC),
                departments=(job.department.strip(),) if job.department else (),
                workplace_type=_mode(job),
                raw=raw,
            )
            for job, raw in zip(jobs, board.positions, strict=True)
            if job.name.strip()
        ]


def _json(response: Any) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise ContractError(f"the answer is not JSON: {exc}") from exc


def _board(data: Any) -> _Board:
    try:
        return _Board.model_validate(data)
    except ValidationError as exc:
        raise ContractError(broken_fields(exc)) from exc


def _place(text: str) -> str:
    """``Los Gatos,California,United States of America`` -> ``Los Gatos, California, United
    States``."""
    parts = [part.strip() for part in text.split(",") if part.strip()]
    return ", ".join("United States" if p == "United States of America" else p for p in parts)


def _mode(job: _Job) -> str | None:
    mode = MODES.get(job.work_location_option or "")
    # Some jobs in "Remote, United States" are marked on-site; the place knows better
    if mode == "onsite" and any("remote" in place.lower() for place in job.locations):
        return None
    return mode


class _Job(BaseModel):
    """The contract. A field without a default must be in every job."""

    id: int
    name: str
    locations: list[str]
    t_create: int
    canonicalPositionUrl: str  # Eightfold mixes both styles
    department: str | None = None
    work_location_option: str | None = None


class _Board(BaseModel):
    positions: list[dict[str, Any]]
    count: int


class _Detail(BaseModel):
    job_description: str | None


_JOBS: TypeAdapter[list[_Job]] = TypeAdapter(list[_Job])
