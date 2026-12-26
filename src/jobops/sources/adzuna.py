"""Adzuna adapter: keyword searches for each profile's roles and cities (JOB-25, R2.1).

Unlike the ATS adapters, Adzuna is a search engine, not a company board. Each unit of
work is one search, "<target role>" in "<city>", built from the profiles in the
database. A search lists the best matches, not everything a company has open, so a
posting missing from one run's results is never counted as gone (``full_listing``).

The source is **off by default**. It runs only when ``JOBOPS_ADZUNA_ENABLED=true`` and
both ``ADZUNA_APP_ID`` and ``ADZUNA_APP_KEY`` are set, because every call is metered:

==========================  =============================
Adzuna plan (2026-12-13)    Limit
==========================  =============================
Pending activation (free)   25 test calls in total
API Access                  500 calls a day, 5,000 a month
Pro                         20,000 calls a month
==========================  =============================

``JOBOPS_ADZUNA_DAILY_CALLS`` and ``JOBOPS_ADZUNA_MONTHLY_CALLS`` (default: the API
Access limits) cap the calls; a run plans only as many searches as the budget has left.
With several regions on, their searches take turns, so one country cannot use up the budget.
Calls are counted in ``run.counts["adzuna"]["calls"]``, which retention never deletes.
"""

from __future__ import annotations

import html
import logging
from datetime import UTC, datetime
from itertools import zip_longest
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import Integer, func, select
from sqlalchemy.orm import Session

from jobops.db.models import Profile, Run
from jobops.regions import REGIONS
from jobops.settings import get_settings
from jobops.sources.base import CompanyTarget, SourceAdapter, SourcePosting
from jobops.sources.http import PoliteClient

if TYPE_CHECKING:
    from sqlalchemy import Engine

log = logging.getLogger(__name__)

API = "https://api.adzuna.com/v1/api/jobs/{site}/search/1"
#: Adzuna's name for each region of ``jobops.regions``
SITES = {"india": "in", "us": "us"}
RESULTS_PER_PAGE = 50  # the most Adzuna returns per call


class AdzunaAdapter(SourceAdapter):
    """Adzuna job search API, India and the US (needs a free or paid app ID and key).

    Endpoints:
        GET https://api.adzuna.com/v1/api/jobs/in/search/1?app_id=...&app_key=...
            &what={role}&where={city}&results_per_page=50&max_days_old={days}
            &sort_by=date&content-type=application/json
        GET https://api.adzuna.com/v1/api/jobs/us/search/1 (the same, when "us" is on)

    Confirmed 2026-12-13 with one live call. The answer is ``{"count", "mean",
    "results": [...]}``; only page 1 is read, so one search costs exactly one call.
    ``api.adzuna.com/robots.txt`` disallows all paths. It is aimed at crawlers, and
    Adzuna issues keys for exactly this API, so this adapter skips the robots check
    (``obeys_robots = False``); the rate limit and call budget still apply. Calls are
    not retried, because a retry is billed too.

    Fields used per result: ``id``, ``title``, ``company.display_name``,
    ``redirect_url``, ``location.display_name`` (such as "Hyderabad, Telangana"),
    ``location.area`` (US only: country, state, county and city), ``created`` (ISO 8601,
    UTC), ``category.label`` and ``description``. The description is a plain-text snippet
    of at most 500 characters, so experience and skills are often missing from Adzuna-only
    postings.

    The US site follows Adzuna's documentation; it was not tried with a live call yet
    (JOB-111). Without ``area`` a US place is read from ``display_name``.
    """

    name = "adzuna"
    default_rate_per_second = 0.5
    obeys_robots = False
    max_attempts = 1
    full_listing = False

    @classmethod
    def enabled(cls) -> bool:
        s = get_settings()
        return bool(
            s.jobops_adzuna_enabled
            and s.adzuna_app_id.strip()
            and s.adzuna_app_key.get_secret_value().strip()
        )

    def targets(self, engine: Engine) -> list[CompanyTarget]:
        """One search per (role, city) across all profiles, in the regions that are on, cut to
        the call budget."""
        with Session(engine) as s:
            rows = s.execute(select(Profile.target_roles, Profile.locations)).all()
        wanted = searches([(list(roles), list(locs)) for roles, locs in rows])
        on = {region.name for region in get_settings().regions}
        wanted = take_turns([search for search in wanted if search.region in on])
        left = calls_left(engine)
        if len(wanted) > left:
            log.warning("adzuna: call budget allows %d of %d searches this run", left, len(wanted))
            wanted = wanted[:left]
        return wanted

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        s = get_settings()
        response = await client.get(
            self.name,
            API.format(site=SITES[company.region or "india"]),
            app_id=s.adzuna_app_id.strip(),
            app_key=s.adzuna_app_key.get_secret_value().strip(),
            what=company.what or "",
            **({"where": company.where} if company.where else {}),
            results_per_page=RESULTS_PER_PAGE,
            max_days_old=s.jobops_adzuna_max_days_old,
            sort_by="date",
            **{"content-type": "application/json"},
        )
        return self.parse(company, response.json())

    def parse(self, company: CompanyTarget, data: Any) -> list[SourcePosting]:
        """Turn one search answer into SourcePostings. Also used for replay."""
        try:
            page = _Page.model_validate(data)
        except ValidationError as exc:
            raise ValueError(f"Adzuna response is not a search result page: {exc}") from exc
        postings: list[SourcePosting] = []
        for raw in page.results:
            try:
                job = _Job.model_validate(raw)
            except ValidationError:
                log.warning("adzuna %s: skipping malformed result %r", company.name, raw)
                continue
            employer = (job.company.display_name if job.company else None) or ""
            if job.title.strip() and employer.strip():
                postings.append(self._posting(job, employer.strip(), raw, company.region))
        return postings

    def _posting(
        self, job: _Job, employer: str, raw: dict[str, Any], region: str | None
    ) -> SourcePosting:
        american = region == "us" or (job.location is not None and job.location.area[:1] == ["US"])
        where = (_us_place if american else _place)(job.location)
        category = (job.category.label if job.category else None) or ""
        text = (job.description or "").strip()
        return SourcePosting(
            source=self.name,
            # Each country has its own site; nothing says that their numbers differ
            external_id=f"us-{job.id}" if american else job.id,
            title=job.title.strip(),
            company=employer,
            url=job.redirect_url or "",
            locations=(where.strip(),) if where.strip() else (),
            posted_at=_parse_time(job.created),
            departments=(category,) if category else (),
            description_html=f"<p>{html.escape(text)}</p>" if text else None,
            raw=raw,
        )


def searches(profiles: list[tuple[list[str], list[dict[str, Any]]]]) -> list[CompanyTarget]:
    """Searches for profiles given as (target roles, locations), without repeats.

    A city becomes ``where``; a country (remote anywhere in it) becomes ``"<role> remote"``,
    in ``India`` or on the whole US site. Ordered city by city, so a budget cut
    drops whole cities last-first rather than one role everywhere.
    """
    from jobops.postings.location import region_of_place  # local: postings imports sources

    seen: dict[tuple[str, str], CompanyTarget] = {}
    for roles, locations in profiles:
        for loc in locations:
            city = str(loc.get("city", "")).strip()
            if not city:
                continue
            region = REGIONS[region_of_place(city)]
            whole = city.casefold() == region.country.casefold()
            where = None if whole and region.name == "us" else city
            for role in roles:
                what = f"{role} remote" if whole else role
                key = (what.casefold(), city.casefold())
                if key not in seen:
                    seen[key] = CompanyTarget(
                        name=f"{what} in {city}",
                        board_slug="",
                        what=what,
                        where=where,
                        region=region.name,
                    )
    return list(seen.values())


def take_turns(wanted: list[CompanyTarget]) -> list[CompanyTarget]:
    """The searches of each region in their order, one region after the other in turns."""
    regions: dict[str | None, list[CompanyTarget]] = {}
    for search in wanted:
        regions.setdefault(search.region, []).append(search)
    rounds = zip_longest(*regions.values())
    return [search for turn in rounds for search in turn if search is not None]


def _place(location: _Location | None) -> str:
    return ((location.display_name if location else None) or "").strip()


def _us_place(location: _Location | None) -> str:
    """ "US, Texas, Travis County, Austin" -> "Austin, Texas, United States". The display name
    has the county where the state belongs."""
    area = location.area if location else []
    state = area[1:2]
    city = area[3:4]
    if state:
        return ", ".join([*city, *state, "United States"])
    place = "" if area else _place(location)
    return f"{place}, United States" if place else "United States"


def calls_used(engine: Engine, since: datetime) -> int:
    """Adzuna calls recorded in runs started at or after ``since``."""
    calls = Run.counts["adzuna"]["calls"].astext.cast(Integer)
    with Session(engine) as s:
        used = s.scalar(select(func.coalesce(func.sum(calls), 0)).where(Run.started_at >= since))
    return int(used or 0)


def calls_left(engine: Engine, now: datetime | None = None) -> int:
    """Calls this run may make: the smaller of what is left today and this month (UTC)."""
    s = get_settings()
    now = now or datetime.now(UTC)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month = day.replace(day=1)
    today = s.jobops_adzuna_daily_calls - calls_used(engine, day)
    this_month = s.jobops_adzuna_monthly_calls - calls_used(engine, month)
    return max(0, min(today, this_month))


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


class _Named(BaseModel):
    display_name: str | None = None


class _Location(_Named):
    area: list[str] = []


class _Category(BaseModel):
    label: str | None = None


class _Job(BaseModel):
    """Just the fields we read; everything else stays in ``raw``."""

    model_config = ConfigDict(coerce_numbers_to_str=True)

    id: str
    title: str
    company: _Named | None = None
    location: _Location | None = None
    redirect_url: str | None = None
    created: str | None = None
    category: _Category | None = None
    description: str | None = None


class _Page(BaseModel):
    results: list[dict[str, Any]]
