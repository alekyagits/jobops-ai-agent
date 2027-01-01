"""Job boards for remote work that offer their jobs for reading (JOB-165).

Himalayas has a public job API and We Work Remotely has RSS feeds. Neither needs a key, and
``JOBOPS_REMOTE_BOARDS=false`` switches both off. Both list jobs of many companies, so:

- only jobs whose title is one of the roles in ``roles.yaml`` are kept;
- a place is written only for the countries of ``jobops.regions``, since these jobs can be open
  to a hundred countries;
- a closed job is found by its own id (``gone``), not by its company.

What the boards ask for in return (terms read 2027-01-01): name them as the source, and send
people to the link they give. Himalayas also asks to drop jobs that have expired, and not to
pass its jobs on to other job boards, search engines or feeds.
"""

from __future__ import annotations

import email.utils
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, ClassVar

from pydantic import BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from jobops.db.models import Posting, PostingSource, Profile
from jobops.regions import REGIONS
from jobops.settings import get_settings
from jobops.sources.base import CompanyTarget, ContractError, SourceAdapter, SourcePosting
from jobops.sources.http import FetchError, PoliteClient
from jobops.sources.sitemap import wanted_title

if TYPE_CHECKING:
    from sqlalchemy import Engine

log = logging.getLogger(__name__)

ANYWHERE = "Remote, Anywhere"


class RemoteBoardAdapter(SourceAdapter):
    """What the two boards share.

    Endpoints:
        none of its own
    """

    full_listing = False

    def __init__(self) -> None:
        #: Jobs of this board that are open in the database, the longest unseen first
        self.stored: list[str] = []
        self.closed: set[str] = set()

    @classmethod
    def enabled(cls) -> bool:
        return get_settings().jobops_remote_boards

    def gone(self) -> set[str]:
        return self.closed

    def read_stored(self, engine: Engine) -> None:
        listings = (
            select(PostingSource.external_id)
            .join(Posting, Posting.id == PostingSource.posting_id)
            .where(PostingSource.source == self.name, Posting.status != "closed")
            # One that was missed is asked about again in the next run, which settles it
            .order_by(PostingSource.missed_runs.desc(), PostingSource.last_seen_at)
        )
        with Session(engine) as s:
            self.stored = list(s.scalars(listings))


class HimalayasAdapter(RemoteBoardAdapter):
    """Himalayas remote jobs API (no authentication).

    Endpoints:
        GET https://himalayas.app/jobs/api/search?q={role}&country={US|IN}&sort=recent
            &exclude_worldwide=true&ai_training=hide&page={n}
        GET https://himalayas.app/jobs/api/companies/{company}/jobs/{job}

    Documented at https://himalayas.app/docs/remote-jobs-api and confirmed 2027-01-01. A search
    answers ``{"jobs": [...], "totalCount", ...}`` with 20 jobs a page; the second address answers
    ``{"job": {...}}``, 410 for a closed job and 404 for an unknown one. Requests without a key
    share one allowance with everybody else, so after a 429 the run leaves this board alone.

    Fields used per job: ``title``, ``companyName``, ``guid`` (its address, the id here),
    ``applicationLink``, ``locationRestrictions`` (country names, empty for the whole world),
    ``pubDate`` and ``expiryDate`` (Unix seconds), ``parentCategories`` and ``description``.
    """

    name = "himalayas"
    default_rate_per_second = 0.5
    pages_per_search: ClassVar[int] = 2
    lookups_per_run: ClassVar[int] = 60
    SITE: ClassVar[str] = "https://himalayas.app"
    COUNTRIES: ClassVar[dict[str, str]] = {"india": "IN", "us": "US"}
    PAGE: ClassVar[int] = 20

    def __init__(self) -> None:
        super().__init__()
        self.found: set[str] = set()
        self.refused = False

    def targets(self, engine: Engine) -> list[CompanyTarget]:
        """One search per role and country of the profiles, then a look at the stored jobs."""
        self.read_stored(engine)
        with Session(engine) as s:
            rows = s.execute(select(Profile.target_roles, Profile.locations)).all()
        wanted = board_searches([(list(roles), list(places)) for roles, places in rows])
        if self.stored:
            wanted.append(CompanyTarget(name="stored jobs", board_slug=""))
        return wanted

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        if self.refused:
            return []
        try:
            if company.what:
                return await self._search(client, company)
            return await self._look_up(client, company)
        except FetchError as exc:
            self.refused = exc.status_code == 429
            raise

    async def _search(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        postings: list[SourcePosting] = []
        for page in range(1, self.pages_per_search + 1):
            response = await client.get(
                self.name,
                f"{self.SITE}/jobs/api/search",
                q=company.what,
                country=self.COUNTRIES[company.region or "us"],
                sort="recent",
                exclude_worldwide="true",
                ai_training="hide",
                page=page,
            )
            data = response.json()
            postings += self.parse(company, data)
            if len(data.get("jobs") or []) < self.PAGE:
                break
        self.found.update(p.external_id for p in postings)
        return postings

    async def _look_up(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        """Stored jobs that no search listed this time: still open, or closed."""
        postings: list[SourcePosting] = []
        unseen = [id_ for id_ in self.stored if id_ not in self.found]
        for id_ in unseen[: self.lookups_per_run]:
            try:
                response = await client.get(self.name, f"{self.SITE}/jobs/api/companies/{id_}")
            except FetchError as exc:
                if exc.status_code in (404, 410):
                    self.closed.add(id_)
                    continue
                log.warning("himalayas: looking up stored jobs stops here: %s", exc)
                break
            if found := self.parse(company, response.json()):
                postings += found
            else:  # expired, or not a job for us any more
                self.closed.add(id_)
        return postings

    def parse(self, company: CompanyTarget, data: Any) -> list[SourcePosting]:
        """Turn one page of a search, or one job, into postings. Also used for replay."""
        try:
            jobs = _Answer.model_validate(data).all_jobs()
        except ValidationError as exc:
            raise ContractError(f"not an answer of the job API: {exc}") from exc
        postings: list[SourcePosting] = []
        wrong = 0
        for raw in jobs:
            try:
                job = _HimalayasJob.model_validate(raw)
            except ValidationError as exc:
                wrong += 1
                log.warning("himalayas %s: skipping a malformed job: %s", company.name, exc)
                continue
            if wanted_title(job.title) and (job.expiryDate or time.time()) >= time.time():
                postings.append(self._posting(job, raw))
        if jobs and wrong == len(jobs):
            raise ContractError(f"none of {wrong} jobs could be read")
        return postings

    def _posting(self, job: _HimalayasJob, raw: dict[str, Any]) -> SourcePosting:
        countries = job.locationRestrictions
        return SourcePosting(
            source=self.name,
            external_id=job.guid.removeprefix(f"{self.SITE}/companies/"),
            title=job.title.strip(),
            company=job.companyName.strip(),
            url=job.applicationLink,
            locations=remote_places(countries) if countries else (ANYWHERE,),
            posted_at=datetime.fromtimestamp(job.pubDate, UTC) if job.pubDate else None,
            departments=tuple(job.parentCategories),
            workplace_type="remote",
            description_html=job.description,
            raw=raw,
        )


class WeWorkRemotelyAdapter(RemoteBoardAdapter):
    """We Work Remotely RSS feeds (no authentication).

    Endpoints:
        GET https://weworkremotely.com/categories/remote-devops-sysadmin-jobs.rss
        GET https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss
        GET https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss
        GET https://weworkremotely.com/categories/remote-programming-jobs.rss

    Offered at https://weworkremotely.com/remote-job-rss-feed to anyone who links back; confirmed
    2027-01-01. A feed has every open job of its category, so a stored job that is in none of them
    is gone. That needs all four, so if one fails the run has nothing from this board.

    Fields used per ``item``: ``title`` ("Company: Job title"), ``guid`` (its address, the id
    here), ``link``, ``region`` ("USA Only", "Anywhere in the World"), ``country`` (names, each
    after a flag), ``category``, ``pubDate``, ``expires_at`` and ``description``.
    """

    name = "weworkremotely"
    default_rate_per_second = 0.5
    SITE: ClassVar[str] = "https://weworkremotely.com"
    FEEDS: ClassVar[tuple[str, ...]] = (
        "remote-devops-sysadmin-jobs",
        "remote-back-end-programming-jobs",
        "remote-full-stack-programming-jobs",
        "remote-programming-jobs",
    )

    def targets(self, engine: Engine) -> list[CompanyTarget]:
        self.read_stored(engine)
        return [CompanyTarget(name="all feeds", board_slug="")]

    def replays(self, url: str) -> bool:
        """The next run reads the feeds again, and they are not JSON."""
        return False

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        found: dict[str, SourcePosting] = {}
        listed: set[str] = set()
        for feed in self.FEEDS:
            response = await client.get(self.name, f"{self.SITE}/categories/{feed}.rss")
            items = feed_items(response.text)
            listed.update(self._id(item) for item in items)
            found.update((p.external_id, p) for p in self.parse(company, items))
        if not listed:
            raise ContractError("no jobs in any feed")
        self.closed = set(self.stored) - listed
        return list(found.values())

    def parse(self, company: CompanyTarget, data: Any) -> list[SourcePosting]:
        """Turn the items of a feed (``feed_items``) into postings."""
        postings: list[SourcePosting] = []
        wrong = 0
        for item in data:
            employer, colon, title = item.get("title", "").partition(": ")
            if not (colon and item.get("guid") and item.get("link")):
                wrong += 1
                log.warning("weworkremotely: skipping a malformed job %r", item.get("title"))
                continue
            expires = _rss_time(item.get("expires_at"))
            if wanted_title(title) and not (expires and expires < datetime.now(UTC)):
                postings.append(self._posting(item, employer.strip(), title.strip()))
        if data and wrong == len(data):
            raise ContractError(f"none of {wrong} jobs could be read")
        return postings

    def _id(self, item: dict[str, str]) -> str:
        return item.get("guid", "").rpartition("/")[2]

    def _posting(self, item: dict[str, str], employer: str, title: str) -> SourcePosting:
        category = item.get("category")
        return SourcePosting(
            source=self.name,
            external_id=self._id(item),
            title=title,
            company=employer,
            url=item["link"],
            locations=_feed_places(item.get("region", ""), item.get("country", "")),
            posted_at=_rss_time(item.get("pubDate")),
            departments=(category,) if category else (),
            workplace_type="remote",
            description_html=item.get("description"),
            raw={key: value for key, value in item.items() if key != "description"},
        )


def board_searches(profiles: list[tuple[list[str], list[dict[str, Any]]]]) -> list[CompanyTarget]:
    """Searches for profiles given as (target roles, locations), without repeats, in the regions
    that are on. "DevOps/SRE" is two searches."""
    from jobops.postings.area import own_regions, switched_on  # local: postings imports sources

    found: dict[tuple[str, str], CompanyTarget] = {}
    for roles, places in profiles:
        for region in own_regions(switched_on(places)):
            for role in (part.strip() for name in roles for part in name.split("/")):
                if role:
                    found.setdefault(
                        (region, role.casefold()),
                        CompanyTarget(
                            name=f"{role} in {REGIONS[region].country}",
                            board_slug="",
                            what=role,
                            region=region,
                        ),
                    )
    return list(found.values())


def remote_places(countries: list[str]) -> tuple[str, ...]:
    """The countries we search among those a job is open to. The others are left out: a country
    can have the name of an American state."""
    return tuple(
        region.remote
        for region in REGIONS.values()
        if any(name.strip().casefold() == region.country.casefold() for name in countries)
    )


def _feed_places(region: str, country: str) -> tuple[str, ...]:
    if region in ("USA Only", "North America Only"):
        return remote_places(["United States"])
    named = [r.country for r in REGIONS.values() if re.search(rf"\b{r.country}\b", country)]
    if region == "Anywhere in the World" and not country:
        return (ANYWHERE,)
    return remote_places(named)


def feed_items(text: str) -> list[dict[str, str]]:
    """The items of an RSS feed, each as the text of its elements."""
    if "<!DOCTYPE" in text.partition("<rss")[0]:  # where entities that blow up are defined
        raise ContractError("an RSS feed with a DOCTYPE")
    try:
        root = ET.fromstring(text)  # noqa: S314 - without a DOCTYPE there are no such entities
    except ET.ParseError as exc:
        raise ContractError(f"not an RSS feed: {exc}") from exc
    if root.tag != "rss":
        raise ContractError(f"not an RSS feed: <{root.tag}>")
    return [
        {child.tag: child.text.strip() for child in item if child.text and child.text.strip()}
        for item in root.iter("item")
    ]


def _rss_time(value: str | None) -> datetime | None:
    try:
        when = email.utils.parsedate_to_datetime(value or "")
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


class _Answer(BaseModel):
    """A page of a search has ``jobs``, a single job has ``job``."""

    jobs: list[dict[str, Any]] | None = None
    job: dict[str, Any] | None = None

    def all_jobs(self) -> list[dict[str, Any]]:
        if self.jobs is None and self.job is None:
            raise ContractError("the answer has neither jobs nor a job")
        return self.jobs if self.jobs is not None else [self.job or {}]


class _HimalayasJob(BaseModel):
    """The contract. A field without a default must be in every job."""

    title: str
    companyName: str  # the API's own names
    guid: str
    applicationLink: str
    locationRestrictions: list[str]
    description: str
    pubDate: int | None = None
    expiryDate: int | None = None
    parentCategories: list[str] = []
