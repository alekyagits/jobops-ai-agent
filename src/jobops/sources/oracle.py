"""Oracle Recruiting adapter: the JSON behind a company's careers page (JOB-133)."""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from typing import Any

from pydantic import BaseModel, TypeAdapter, ValidationError

from jobops.sources.base import CompanyTarget, ContractError, SourcePosting
from jobops.sources.described import DescribedAdapter, broken_fields, split_slug
from jobops.sources.http import PoliteClient

API = "https://{host}/hcmRestApi/resources/latest"
PAGE = 100
MOST_PAGES = 50
MODES = {"remote": "remote", "hybrid": "hybrid", "on-site": "onsite"}


class OracleAdapter(DescribedAdapter):
    """Oracle Recruiting Cloud careers site (public, read-only, no authentication).

    Endpoints:
        GET https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitions
            ?onlyData=true&expand=requisitionList.secondaryLocations
            &finder=findReqs;siteNumber={site},limit=100,offset={n},sortBy=POSTING_DATES_DESC
        GET https://{host}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails
            ?onlyData=true&finder=ById;Id="{id}",siteNumber={site}

    ``board_slug`` is ``host/site``, such as ``example.fa.ocs.oraclecloud.com/CX_1``; both are
    in the address of the careers page. Confirmed 2026-12-26 with Akamai, whose host has no
    ``robots.txt``. The list is ``items[0].requisitionList`` with the total in
    ``items[0].TotalJobsCount``; the second address has the description of one job.

    A job without one of the fields below raises ``ContractError``: ``Id``, ``Title``,
    ``PostedDate``, ``PrimaryLocation`` and ``secondaryLocations[].Name``. ``WorkplaceType``
    is used if present.
    """

    name = "oracle"
    default_rate_per_second = 1.0

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        host, site = split_slug(company)
        found: dict[str, SourcePosting] = {}
        for page in range(MOST_PAGES):
            start = page * PAGE
            response = await client.get(
                self.name,
                f"{API.format(host=host)}/recruitingCEJobRequisitions",
                onlyData="true",
                expand="requisitionList.secondaryLocations",
                finder=f"findReqs;siteNumber={site},limit={PAGE},offset={start},"
                "sortBy=POSTING_DATES_DESC",
            )
            board = _board(_json(response))
            found.update((p.external_id, p) for p in self._postings(company, board))
            if start + PAGE >= board.TotalJobsCount:
                return await self.described(client, company, list(found.values()))
            if not board.requisitionList:
                raise ContractError(f"the list ends at {start} of {board.TotalJobsCount} jobs")
        raise ContractError(f"more than {MOST_PAGES} pages")

    async def description(
        self, client: PoliteClient, company: CompanyTarget, posting: SourcePosting
    ) -> str | None:
        host, site = split_slug(company)
        response = await client.get(
            self.name,
            f"{API.format(host=host)}/recruitingCEJobRequisitionDetails",
            onlyData="true",
            finder=f'ById;Id="{posting.raw["Id"]}",siteNumber={site}',
        )
        try:
            items = _Details.model_validate(_json(response)).items
        except ValidationError as exc:
            raise ContractError(broken_fields(exc)) from exc
        if not items:  # closed since the list was read
            return None
        job = items[0]
        parts = (
            job.ExternalDescriptionStr,
            job.ExternalResponsibilitiesStr,
            job.ExternalQualificationsStr,
        )
        return "\n".join(filter(None, parts)) or None

    def parse(self, company: CompanyTarget, data: Any) -> list[SourcePosting]:
        """Turn one page into postings. Raises ContractError when its shape changed."""
        return self._postings(company, _board(data))

    def _postings(self, company: CompanyTarget, board: _Board) -> list[SourcePosting]:
        host, site = split_slug(company)
        try:
            jobs = _JOBS.validate_python(board.requisitionList)
        except ValidationError as exc:
            raise ContractError(broken_fields(exc)) from exc
        return [
            SourcePosting(
                source=self.name,
                # Ids are short numbers, counted by each company
                external_id=f"{host.split('.')[0]}-{job.Id}",
                title=job.Title.strip(),
                company=company.name,
                url=f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{job.Id}",
                locations=tuple(
                    dict.fromkeys(
                        place.strip()
                        for place in (
                            job.PrimaryLocation,
                            *(x.Name for x in job.secondaryLocations),
                        )
                        if place and place.strip()
                    )
                ),
                posted_at=datetime.combine(job.PostedDate, time(), tzinfo=UTC),
                workplace_type=MODES.get((job.WorkplaceType or "").lower()),
                raw=raw,
            )
            for job, raw in zip(jobs, board.requisitionList, strict=True)
            if job.Title.strip()
        ]


def _json(response: Any) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise ContractError(f"the answer is not JSON: {exc}") from exc


def _board(data: Any) -> _Board:
    try:
        items = _Boards.model_validate(data).items
    except ValidationError as exc:
        raise ContractError(broken_fields(exc)) from exc
    if len(items) != 1:
        raise ContractError(f"expected one job list, got {len(items)}")
    return items[0]


class _Place(BaseModel):
    Name: str | None  # Oracle's own field names


class _Job(BaseModel):
    """The contract. A field without a default must be in every job."""

    Id: str
    Title: str
    PostedDate: date
    PrimaryLocation: str | None
    secondaryLocations: list[_Place]
    WorkplaceType: str | None = None


class _Board(BaseModel):
    TotalJobsCount: int
    requisitionList: list[dict[str, Any]]


class _Boards(BaseModel):
    items: list[_Board]


class _Detail(BaseModel):
    ExternalDescriptionStr: str | None
    ExternalResponsibilitiesStr: str | None = None
    ExternalQualificationsStr: str | None = None


class _Details(BaseModel):
    items: list[_Detail]


_JOBS: TypeAdapter[list[_Job]] = TypeAdapter(list[_Job])
