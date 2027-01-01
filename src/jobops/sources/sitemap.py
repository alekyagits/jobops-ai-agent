"""Career sites without a job API: their sitemap, and the data for search engines (JOB-140).

A sitemap lists every job by its address, and the address has the title in it. Only jobs whose
title is one of the roles in ``roles.yaml`` are opened, each page once: what was read is taken
from the database afterwards, so a run costs the sitemap and the jobs that are new. An edit of
a job is not noticed.
"""

from __future__ import annotations

import html
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar, cast
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, ValidationError, field_validator
from selectolax.lexbor import LexborHTMLParser
from sqlalchemy import select
from sqlalchemy.orm import Session

from jobops.db.models import Posting, PostingSource, RawFetch, Run
from jobops.sources.base import CompanyTarget, ContractError, SourceAdapter, SourcePosting
from jobops.sources.described import broken_fields
from jobops.sources.http import FetchError, PoliteClient

if TYPE_CHECKING:
    from sqlalchemy import Engine

log = logging.getLogger(__name__)

MOST_SITEMAPS = 80
#: With this many new pages read and not one job in them, the pages have changed.
ENOUGH_PAGES = 3
#: The addresses of job pages. ``title`` can end with the place, which does no harm.
JOB_PAGES = tuple(
    re.compile(pattern)
    for pattern in (
        r"/job(?:-detail)?/(?P<id>[A-Z]*\d{4,}[A-Z]*)/(?P<title>[^/]+)/?$",
        r"/job/[^/]+/(?P<title>[^/]+)/\d+/(?P<id>\d+)/?$",
        r"/job/(?P<title>[^/]+)-jid-(?P<id>\d+)/?$",
    )
)
LOC = re.compile(r"<loc>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</loc>", re.S)
LASTMOD = re.compile(r"<lastmod>\s*(.*?)\s*</lastmod>", re.S)
#: A code can be a state as well: IL is Israel here, and Illinois for the location parser.
COUNTRIES = {
    "US": "United States",
    "USA": "United States",
    "IN": "India",
    "CA": "Canada",
    "DE": "Germany",
    "GB": "United Kingdom",
    "IL": "Israel",
}
AT_HOME = re.compile(r"\b(?:work (?:at|from) home|virtual|remote)\b", re.I)
#: Remote in more states than this is written as remote in the whole country.
MANY_STATES = 10
#: Titles that share a word with a role: "Pharmacy Technician - Front End" is a shop job.
SHOP = re.compile(r"\bpharmacy\b", re.I)


@dataclass(frozen=True)
class Page:
    """One job in a sitemap."""

    id: str
    title: str
    url: str
    changed: str = ""  # ISO 8601, if the site says it

    @property
    def age(self) -> tuple[str, int]:
        """Sorts the newest last; numbers go up where there is no date."""
        return self.changed, int(re.sub(r"\D", "", self.id.rpartition("/")[2]))


class SitemapAdapter(SourceAdapter):
    """Public career pages, as a search engine reads them (no authentication).

    Endpoints:
        GET https://{host}/{path}          the sitemap, or an index of sitemaps on that host
        GET https://{host}/.../job/...     a job page from the sitemap

    ``board_slug`` is ``host/path`` of the sitemap, such as ``jobs.example.com/sitemap.xml``.
    Confirmed 2026-12-27 with the companies in the watchlist: robots.txt allows both addresses,
    and each job page has a schema.org ``JobPosting`` in an ``application/ld+json`` script.

    A sitemap without jobs, or new pages without a ``JobPosting`` that has ``title``,
    ``description`` and ``jobLocation``, raise ``ContractError``. ``datePosted`` and
    ``jobLocationType`` are used if present.
    """

    name = "sitemap"
    default_rate_per_second = 1.0
    pages_per_run: ClassVar[int] = 60  # per company; the others follow in the next runs

    def __init__(self) -> None:
        self.stored: dict[str, SourcePosting] = {}
        self.read: set[str] = set()

    def targets(self, engine: Engine) -> list[CompanyTarget]:
        listings = (
            select(PostingSource.external_id, PostingSource.url, Posting)
            .join(Posting, Posting.id == PostingSource.posting_id)
            .where(PostingSource.source == self.name)
        )
        # Pages that gave no posting (another country, say) are not read again while their
        # answer is kept. Those of a run that failed may not have been stored.
        pages = (
            select(RawFetch.url)
            .join(Run, Run.id == RawFetch.run_id)
            .where(RawFetch.source == self.name, RawFetch.status_code.in_((200, 404, 410)))
            .where(Run.status.in_(("succeeded", "partial")))
        )
        with Session(engine) as s:
            self.stored = {
                external_id: _from_store(external_id, url, posting)
                for external_id, url, posting in s.execute(listings)
            }
            self.read = {page.id for url in s.scalars(pages) if (page := job_page(url))}
        return super().targets(engine)

    def replays(self, url: str) -> bool:
        """The next run reads the sitemap again."""
        return False

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        listed = await self._listed(client, company)
        known = [self.stored[id_] for id_ in listed if id_ in self.stored]
        new = [
            page
            for page in listed.values()
            if page.id not in self.stored and page.id not in self.read and wanted_title(page.title)
        ]
        new.sort(key=lambda page: page.age, reverse=True)
        return known + await self._read(client, company, new[: self.pages_per_run])

    async def _listed(self, client: PoliteClient, company: CompanyTarget) -> dict[str, Page]:
        """Every job of the site, by id."""
        host, _, path = company.board_slug.partition("/")
        if not path:
            raise ValueError(f"{company.name}: board_slug must be host/path")
        waiting, asked = [f"https://{host}/{path}"], set[str]()
        found: dict[str, Page] = {}
        while waiting:
            url = waiting.pop(0)
            if url in asked:
                continue
            if len(asked) == MOST_SITEMAPS:
                raise ContractError(f"more than {MOST_SITEMAPS} sitemaps")
            asked.add(url)
            text = (await client.get(self.name, url)).text
            if "<sitemapindex" in text:
                waiting += [u for u in _addresses(text) if _on(host, u)]
            elif "<urlset" in text:
                found.update((p.id, p) for p in job_pages(text) if _on(host, p.url))
            else:
                raise ContractError(f"not a sitemap: {url}")
        if not found:
            raise ContractError("no jobs in the sitemap")
        return found

    async def _read(
        self, client: PoliteClient, company: CompanyTarget, pages: list[Page]
    ) -> list[SourcePosting]:
        postings: list[SourcePosting] = []
        read, wrong = 0, ""
        for page in pages:
            try:
                response = await client.get(self.name, page.url)
            except FetchError as exc:
                if exc.status_code in (404, 410):  # closed since the sitemap was made
                    continue
                log.warning("sitemap %s: job pages stop here: %s", company.name, exc)
                break
            read += 1
            try:
                postings += self.parse(company, {"page": page, "html": response.text})
            except ContractError as exc:
                wrong = str(exc)
                log.warning("sitemap %s: %s: %s", company.name, page.url, exc)
        if read >= ENOUGH_PAGES and not postings:
            raise ContractError(f"none of {read} job pages could be read: {wrong}")
        return [p for p in postings if _in_regions(company, p)]

    def parse(self, company: CompanyTarget, data: Any) -> list[SourcePosting]:
        """Turn ``{"page": Page, "html": text}`` into its posting."""
        page: Page = data["page"]
        raw = _job_posting(data["html"])
        try:
            job = _Job.model_validate(raw)
        except ValidationError as exc:
            raise ContractError(broken_fields(exc)) from exc
        return [
            SourcePosting(
                source=self.name,
                external_id=page.id,
                title=html.unescape(job.title).strip(),
                company=company.name,
                url=page.url,
                locations=_places(job.jobLocation),
                posted_at=_day(job.datePosted),
                workplace_type="remote" if job.jobLocationType == "TELECOMMUTE" else None,
                # Some sites escape the HTML once more
                description_html=job.description
                if "</" in job.description
                else html.unescape(job.description),
                raw=raw,
            )
        ]


def job_page(url: str, changed: str = "") -> Page | None:
    """The job an address is for; the id has the host, as every site counts for itself."""
    parts = urlsplit(url)
    for pattern in JOB_PAGES:
        if match := pattern.search(parts.path):
            title = unquote(match["title"]).replace("-", " ")
            return Page(f"{parts.hostname}/{match['id']}", title, url, changed)
    return None


def job_pages(sitemap: str) -> list[Page]:
    pages: list[Page | None] = []
    for entry in sitemap.split("<url>")[1:]:
        if urls := _addresses(entry):
            changed = LASTMOD.search(entry)
            pages.append(job_page(urls[0], changed[1] if changed else ""))
    return [page for page in pages if page]


def _addresses(text: str) -> list[str]:
    return [html.unescape(url.strip()) for url in LOC.findall(text)]


def _on(host: str, url: str) -> bool:
    parts = urlsplit(url)
    return parts.scheme == "https" and parts.netloc == host


def wanted_title(title: str) -> bool:
    """Whether a title is one of the roles in ``roles.yaml``."""
    from jobops.scoring.rules import default_roles, is_role  # local: scoring imports sources

    roles = default_roles()
    return not SHOP.search(title) and any(is_role(title, name, roles) for name in roles.by_name)


def _in_regions(company: CompanyTarget, posting: SourcePosting) -> bool:
    """These sites list the whole world; a company of one region is read for that one."""
    from jobops.postings import from_source  # local: postings imports sources
    from jobops.regions import regions_of

    found = {region.name for region in regions_of(from_source(posting).locations)}
    return not company.regions or bool(found.intersection(company.regions))


def _from_store(external_id: str, url: str, posting: Posting) -> SourcePosting:
    return SourcePosting(
        source=SitemapAdapter.name,
        external_id=external_id,
        title=posting.title,
        company=posting.company_name,
        url=url,
        locations=tuple(posting.locations),
        posted_at=posting.posted_at,
        workplace_type=posting.work_mode if posting.work_mode != "unknown" else None,
        description_html=posting.description_html,
    )


def _job_posting(page: str) -> dict[str, Any]:
    for script in LexborHTMLParser(page).css('script[type="application/ld+json"]'):
        try:
            data: Any = json.loads(script.text(), strict=False)
        except ValueError:
            continue
        if isinstance(data, dict) and "@graph" in data:
            data = cast(dict[str, Any], data)["@graph"]
        for item in cast(list[Any], data if isinstance(data, list) else [data]):
            if isinstance(item, dict) and cast(dict[str, Any], item).get("@type") == "JobPosting":
                return cast(dict[str, Any], item)
    raise ContractError("the page has no JobPosting")


def _day(text: str | None) -> datetime | None:
    """``2026-12-24``, a full ISO 8601 time, or ``12/24/2026``."""
    text = re.sub(r"^(\d\d)/(\d\d)/(\d{4})$", r"\3-\1-\2", text or "")
    try:
        day = datetime.fromisoformat(text)
    except ValueError:
        return None
    return day if day.tzinfo else day.replace(tzinfo=UTC)


def _places(places: list[_Place]) -> tuple[str, ...]:
    found: list[str] = list(dict.fromkeys(name for place in places if (name := _place(place))))
    remote = [place for place in found if place.startswith("Remote, ")]
    if len(remote) > MANY_STATES and all(p.endswith(", United States") for p in remote):
        found = ["Remote, United States", *(p for p in found if p not in remote)]
    return tuple(found)


def _place(place: _Place) -> str:
    where = place.address
    country = where.addressCountry
    name = (country.get("name") if isinstance(country, dict) else country) or ""
    if len(name) == 2:
        name = COUNTRIES.get(name.upper(), f"country {name.upper()}")
    city = " ".join((where.addressLocality or "").split())
    if AT_HOME.search(city):
        city = "Remote"
    region = (where.addressRegion or "").strip()
    parts = (city, "" if region.isdigit() else region, COUNTRIES.get(name, name).strip())
    return ", ".join(dict.fromkeys(filter(None, parts)))


class _Address(BaseModel):
    addressLocality: str | None = None  # schema.org's own names
    addressRegion: str | None = None
    addressCountry: str | dict[str, Any] | None = None


class _Place(BaseModel):
    address: _Address


class _Job(BaseModel):
    """The contract. A field without a default must be in every job."""

    title: str
    description: str
    jobLocation: list[_Place]
    datePosted: str | None = None
    jobLocationType: str | None = None

    @field_validator("jobLocation", mode="before")
    @classmethod
    def _always_a_list(cls, value: Any) -> Any:
        return [value] if isinstance(value, dict) else value
