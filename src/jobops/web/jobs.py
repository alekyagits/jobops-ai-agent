"""The ranked job list at ``/`` (R6.1, JOB-45) and the job card at ``/jobs/ID`` (JOB-46),
both with save, skip and applied buttons (JOB-47). A tailored resume is a PDF at
``/jobs/ID/resume.pdf`` (JOB-53), made on request.

The server renders everything. HTMX swaps the list when a filter changes; without
JavaScript the same form works with its Apply button. Filters live in the URL, so a view
can be bookmarked. ``skills`` (names with commas between) and ``match`` (all or any) search
by tool; ``/skills/suggest`` completes what is typed (JOB-84). An unknown filter value counts
as "any" rather than an error.

The page shows personal data and can run without a sign-in, so like ``/mcp`` it answers only to
the host names it was set up for: otherwise a web page could read it through DNS rebinding. For
the same reason a button click counts only when it comes from JobOps' own pages
(``jobops.web.guards``).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal, cast
from urllib.parse import urlencode, urlsplit

import httpx2 as httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import Engine
from starlette.datastructures import QueryParams

from jobops.decisions import ACTIONS, Action, decide
from jobops.inbox import FIT_LABELS, SPONSORSHIP_LABELS, board_check, salary_text
from jobops.limits import SIGN_IN_TRIES, SIGN_IN_WITHIN, Limiter, client_of
from jobops.links import say_closed, say_open
from jobops.notes import MAX_LENGTH, find_note, save_note
from jobops.outbox import Mail, send
from jobops.postings.job_skills import named_skills
from jobops.postings.location import region_of_place
from jobops.postings.skills import default_index
from jobops.postings.work_rules import rules_of_jobs
from jobops.regions import REGIONS, Region, regions_of
from jobops.resume import render
from jobops.role_tailoring.render import render_role
from jobops.role_tailoring.stored import find_role_resume
from jobops.scoring.card import Fit, JobCard, job_card, job_fits, score_parts
from jobops.scoring.ranking import (
    JobFilter,
    ProfileChoice,
    RankedJob,
    Show,
    Sort,
    job_counts,
    ranked_jobs,
    skill_counts,
)
from jobops.scoring.rules import role_match
from jobops.settings import get_settings
from jobops.tailored import find_tailored
from jobops.web.add import add_router
from jobops.web.agent import agent_router, helper_command
from jobops.web.chat import chat_part, chat_router
from jobops.web.companies import company_tone
from jobops.web.guards import HEADERS, local_only, own_page_only
from jobops.web.mailbox import mailbox_router
from jobops.web.password import password_router
from jobops.web.second_step import second_step_router
from jobops.web.sign_in import sign_in_router
from jobops.web.sources import source_text
from jobops.web.start import start_router
from jobops.web.tailor import clicked_region, tailor_links, tailor_router
from jobops.web.tracker import tracker_router
from jobops.web.users import users_router
from jobops.web.visit import Visit, visits

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
STATIC_DIR = HERE / "static"
PAGE_SIZE = 50

MODE_LABELS = {
    "onsite": "On-site",
    "hybrid": "Hybrid",
    "remote": "Remote",
    "unknown": "Not stated",
}
PART_LABELS = {
    "role_fit": "Role fit",
    "skills": "Skills",
    "experience": "Experience",
    "location": "Location",
    "freshness": "Freshness",
}
SHOW_LABELS = {
    "found": "From inbox",
    "saved": "Saved",
    "applied": "Applied",
    "interviewing": "Interviewing",
    "skipped": "Skipped",
}
SORT_LABELS = {"newest": "Newest", "company": "Company A\u2013Z"}
#: The tiles above the list: a name of JobCounts, its label, its icon, and the filter it stands for.
TILES = (
    ("new", "New today", "spark", {"days": "1"}),
    ("found", "From inbox", "bag", {"show": "found"}),
    ("saved", "Saved", "heart", {"show": "saved"}),
    ("applied", "Applied", "check", {"show": "applied"}),
    ("interviewing", "Interviews", "people", {"show": "interviewing"}),
)
#: The jobs to start with, above the list: how many, and the lowest score that is good enough.
MAX_PICKS = 3
PICK_SCORE = 70
#: Years a person has. A job is shown when the range it asks for includes them.
EXPERIENCE_LABELS = {
    "0": "Fresher",
    "1": "1 year",
    **{str(n): f"{n} years" for n in (2, 3, 4, 5, 6, 7, 8, 9, 10, 12, 15)},
    "unknown": "Not stated",
}
#: Skills one search can ask for, and suggestions shown for what is typed.
MAX_SKILLS = 10
MAX_SUGGESTIONS = 8
MIN_SCORES = (50, 60, 70, 80, 90)
#: Lowest score of each colour tier, best first. Anything lower is "low".
SCORE_TIERS = ((88.0, "high"), (70.0, "mid"))
MAX_AGES = {1: "Last 24 hours", 3: "Last 3 days", 7: "Last week", 14: "Last 2 weeks",
            30: "Last 30 days"}  # fmt: skip


#: What the badge says after the years: how they compare with the person's own.
EXPERIENCE_FITS = {
    "fits": "fits you",
    "more": "a bit more",
    "much more": "asks for more",
    "less": "below your level",
}
#: Posted this many days ago or less is still marked as recent in the list.
RECENT_DAYS = 3
#: Skills shown on a row: those the person has, and those they miss.
MAX_HAVE = 3
MAX_LACKING = 2
#: A person found that a job on no board is closed, or that it is open after all (JOB-166).
type Closing = Literal["closed", "reopen"]
#: What a button in the list did, by what the job was before, and the action that takes it back.
TOASTS: dict[tuple[str, str | None], tuple[str, Action | None]] = {
    ("save", None): ("Saved to your tracker", "undo"),
    ("save", "applied"): ("No longer marked applied", "applied"),
    ("applied", None): ("Marked as applied", "retract"),
    ("applied", "saved"): ("Marked as applied", "save"),
    ("skip", None): ("Job skipped", "undo"),
    ("skip", "saved"): ("Job skipped", "save"),
    ("undo", "saved"): ("Removed from your tracker", "save"),
    ("undo", "skipped"): ("Back in the list", "skip"),
}


@dataclass(frozen=True)
class Toast:
    text: str
    back: Action | Closing | None = None


@dataclass(frozen=True)
class SkillChip:
    name: str
    kind: str  # "have", "lacking", or "named": in the posting, but not in the score
    searched: bool


@dataclass(frozen=True)
class SkillLine:
    """The skills of a job in the list."""

    chips: Sequence[SkillChip]
    rest: Sequence[str]  # not shown
    matched: int
    total: int


@dataclass(frozen=True)
class Select:
    """One filter of the form, or the sort order. The empty value is "any", or best score."""

    name: str
    label: str
    any_label: str
    options: Sequence[tuple[str, str]]
    selected: str = ""


@dataclass(frozen=True)
class Tile:
    name: str  # its colour, ``.tile-NAME`` in app.css
    label: str
    icon: str
    count: int
    url: str
    current: bool  # the list shows exactly this


@dataclass(frozen=True)
class Chip:
    """A filter in use. The address is the same list without it."""

    text: str
    url: str


@dataclass(frozen=True)
class SkillSearch:
    """The skills searched for, with the addresses of the searches one click away."""

    skills: tuple[str, ...]
    match: str  # "any", or empty for all
    chips: Sequence[Chip]  # each skill, and the search without it
    all_url: str
    any_url: str


def _chip_text(name: str, value: str, label: str) -> str:
    match name:
        case "score":
            return f"Score {value}+"
        case "mode" if value == "unknown":
            return "Work mode not stated"
        case "experience" if value == "unknown":
            return "Experience not stated"
        case "experience":
            return f"Experience: {label.lower()}"
        case "days":
            return f"Posted: {label.lower()}"
        case _:
            return label


def _city_label(city: str) -> str:
    countries = {region.country for region in REGIONS.values()}
    return f"Remote in {city}" if city in countries else city


def region_buttons() -> Sequence[Region]:
    """The buttons in the header, one per country. With one country there is nothing to choose."""
    regions = get_settings().regions
    return regions if len(regions) > 1 else []


def list_region(profile: ProfileChoice, params: Mapping[str, str]) -> str | None:
    """The country of the list: the button that was clicked, else the person's own. ``None``
    without buttons."""
    names = [region.name for region in region_buttons()]
    if params.get("region") in names:
        return params["region"]
    own = [name for name in names if name in profile.regions]
    return next(iter(own or names), None)


def countries_off(profile: ProfileChoice) -> list[str]:
    """The countries of this person, when none of them is searched at the moment."""
    on = {region.name for region in get_settings().regions}
    if on & set(profile.regions):
        return []
    return [REGIONS[name].country for name in profile.regions]


def job_countries(job: RankedJob) -> list[str]:
    """The tag of a job: where it is. Nothing while only one country is searched."""
    if len(get_settings().regions) < 2:
        return []
    return [region.country for region in regions_of(job.locations)]


def _cities(profile: ProfileChoice, region: str | None) -> list[str]:
    """The person's cities in the country of the list."""
    return [c for c in profile.cities if region is None or region_of_place(c) == region]


def _selects(profile: ProfileChoice, params: Mapping[str, str]) -> list[Select]:
    cities = _cities(profile, list_region(profile, params))
    specs = [
        Select("role", "Role", "Any role", [(r, r) for r in profile.roles]),
        *(
            [Select("city", "City", "Any city", [(c, _city_label(c)) for c in cities])]
            if cities
            else []
        ),
        Select("mode", "Work mode", "Any work mode", list(MODE_LABELS.items())),
        Select("experience", "Experience", "Any experience", list(EXPERIENCE_LABELS.items())),
        Select("score", "Score", "Any score", [(str(n), f"{n} or more") for n in MIN_SCORES]),
        Select("days", "Posted", "Any time", [(str(d), text) for d, text in MAX_AGES.items()]),
        Select("show", "Show", "All but applied and skipped", list(SHOW_LABELS.items())),
        Select("sort", "Sort by", "Best score", list(SORT_LABELS.items())),
    ]
    chosen: list[Select] = []
    for spec in specs:
        value = params.get(spec.name, "")
        known = value in {v for v, _ in spec.options}
        chosen.append(
            Select(spec.name, spec.label, spec.any_label, spec.options, value if known else "")
        )
    return chosen


def _skills(text: str) -> tuple[str, ...]:
    """The skills of a ``skills`` parameter by name, each once. Unknown ones are left out."""
    found = [default_index().find(part) for part in text.split(",") if part.strip()]
    return tuple(dict.fromkeys(skill.name for skill in found if skill))[:MAX_SKILLS]


def _with_skills(values: Mapping[str, str], skills: Sequence[str]) -> dict[str, str]:
    """The values for these skills instead. One skill, or none, needs no ``match``."""
    rest = {k: v for k, v in values.items() if k not in ("skills", "match")}
    if skills:
        rest["skills"] = ",".join(skills)
    if values.get("match") == "any" and len(skills) > 1:
        rest["match"] = "any"
    return rest


def _chosen(
    profile: ProfileChoice, selects: Sequence[Select], params: QueryParams
) -> dict[str, str]:
    """What the address asks for and JobOps knows, by parameter name, and always the country."""
    region = list_region(profile, params)
    values = {"region": region} if region else {}
    values |= {s.name: s.selected for s in selects if s.selected}
    # Without JavaScript the form sends the chosen skills and the typed ones separately.
    skills = _skills(",".join(params.getlist("skills")))
    return _with_skills(values | {"match": params.get("match", "")}, skills)


def _job_filter(values: Mapping[str, str]) -> JobFilter:
    experience = values.get("experience")
    return JobFilter(
        role=values.get("role"),
        region=values.get("region"),
        city=values.get("city"),
        work_mode=values.get("mode"),
        experience=int(experience)
        if experience and experience != "unknown"
        else ("unknown" if experience else None),
        min_score=int(values["score"]) if "score" in values else None,
        max_age_days=int(values["days"]) if "days" in values else None,
        show=cast("Show | None", values.get("show")),
        sort=cast("Sort | None", values.get("sort")),
        skills=_skills(values.get("skills", "")),
        match="any" if "match" in values else "all",
    )


def _page_number(text: str) -> int:
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 6 else 1


def score_tier(score: float) -> str:
    """The colour tier of a score, judged by the number shown (one decimal)."""
    return next((name for low, name in SCORE_TIERS if round(score, 1) >= low), "low")


def days_ago(when: datetime, now: datetime) -> str:
    days = max(0, (now - when).days)
    if days == 0:
        return "today"
    return "1 day ago" if days == 1 else f"{days} days ago"


def freshness(when: datetime, now: datetime) -> str:
    """How much the posting time stands out: early applications count most."""
    days = (now - when).days
    return "today" if days < 1 else "recent" if days <= RECENT_DAYS else "older"


def greeting(now: datetime) -> str:
    hour = now.astimezone(get_settings().jobops_timezone).hour
    return f"Good {'morning' if 4 <= hour < 12 else 'afternoon' if 12 <= hour < 17 else 'evening'}"


def years(low: float | None, high: float | None) -> str:
    """``2-4 yrs``, ``3+ yrs``, or nothing when the posting does not say."""
    if low is None and high is None:
        return ""
    if high is None:
        return f"{low:g}+ yrs"
    if low is None:
        return f"up to {high:g} yrs"
    return f"{low:g} yrs" if low == high else f"{low:g}-{high:g} yrs"


def score_text(score: float) -> str:
    """One decimal, and none for a whole number."""
    return f"{round(score, 1):g}"


def skill_line(fit: Fit, named: Sequence[str], searched: Sequence[str]) -> SkillLine:
    """The skills searched for first, then some the person has, then some they miss."""
    place = {name: n for n, name in enumerate(named)}

    def ordered(names: Sequence[str]) -> list[str]:  # as the posting's own list has them
        return sorted(names, key=lambda name: place.get(name, len(place)))

    asked = [s for s in searched if s in place]
    have = [s for s in ordered(fit.matched) if s not in asked]
    lacking = [s for s in ordered(fit.missing) if s not in asked]

    room = max(0, MAX_HAVE - len(asked))

    def chip(name: str) -> SkillChip:
        kind = "have" if name in fit.matched else "lacking" if name in fit.missing else "named"
        return SkillChip(name, kind, name in asked)

    return SkillLine(
        chips=[chip(s) for s in (*asked, *have[:room], *lacking[:MAX_LACKING])],
        rest=have[room:] + lacking[MAX_LACKING:],
        matched=len(fit.matched),
        total=len(fit.matched) + len(fit.missing),
    )


def web_link(url: str) -> str | None:
    """The link if it is http(s). Links come from job boards, so ``javascript:`` is not."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    return url if parts.scheme in ("http", "https") and parts.netloc else None


def _posting_id(text: str) -> int | None:
    return int(text) if text.isascii() and text.isdigit() and len(text) <= 18 else None


def _signed_in(request: Request) -> dict[str, Any]:
    """For every page: who is signed in, if anybody, and the ways to sign in."""
    settings = get_settings()
    name = getattr(request.state, "signed_in", None)
    return {
        "signed_in": name,
        "helper_command": helper_command(name),
        "region_buttons": region_buttons(),
        "requests_waiting": getattr(request.state, "waiting", None),  # a number for admins
        "open_sign_up": settings.jobops_open_sign_up,
        "with_google": settings.google_sign_in_on,
        "with_password": settings.password_sign_in_on,
    }


def jobs_router(
    system: Engine,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    google: httpx.BaseTransport | None = None,
    post: Callable[[Mail], object] = send,
) -> APIRouter:
    """Every page. ``google`` and ``post`` replace Google and the mail server in tests."""
    router = APIRouter(tags=["ui"], dependencies=[Depends(local_only)])
    templates = Jinja2Templates(directory=HERE / "templates", context_processors=[_signed_in])
    visit = visits(system)
    helpers = {
        "fit_labels": FIT_LABELS,
        "sponsorship_labels": SPONSORSHIP_LABELS,
        "salary_text": salary_text,
        "days_ago": days_ago,
        "source_text": source_text,
        "freshness": freshness,
        "recent_days": RECENT_DAYS,
        "job_countries": job_countries,
        "score_tier": score_tier,
        "score_text": score_text,
        "company_tone": company_tone,
        "skill_line": skill_line,
        "experience_labels": EXPERIENCE_FITS,
        "years": years,
        "web_link": web_link,
        "mode_labels": MODE_LABELS,
        "part_labels": PART_LABELS,
    }

    def no_profile(request: Request, me: Visit) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            "no_profile.html",
            {"profiles": me.profiles, "profile": None},
            status_code=404 if me.profiles else 200,
            headers=HEADERS,
        )

    def address(path: str, profile: ProfileChoice, values: Mapping[str, str], page: int) -> str:
        query = {"profile": profile.slug, **values}
        return f"{path}?" + urlencode(query | ({"page": str(page)} if page > 1 else {}))

    def skill_search(profile: ProfileChoice, values: Mapping[str, str]) -> SkillSearch:
        skills = _skills(values.get("skills", ""))

        def url(names: Sequence[str], match: str) -> str:
            return address("/", profile, _with_skills({**values, "match": match}, names), 1)

        match = values.get("match", "")
        return SkillSearch(
            skills=skills,
            match=match,
            chips=[Chip(name, url([s for s in skills if s != name], match)) for name in skills],
            all_url=url(skills, ""),
            any_url=url(skills, "any"),
        )

    def links(profile: ProfileChoice, values: Mapping[str, str], page: int) -> dict[str, object]:
        """Addresses for one job that remember the list's filters, and which view is shown."""

        def job_url(posting_id: int) -> str:
            return address(f"/jobs/{posting_id}", profile, values, page)

        def action_url(posting_id: int, action: str, view: str) -> str:
            return address(f"/jobs/{posting_id}/{action}", profile, values, page) + f"&view={view}"

        return {
            "job_url": job_url,
            "action_url": action_url,
            "drawer_url": lambda posting_id: address(  # pyright: ignore[reportUnknownLambdaType]
                f"/jobs/{posting_id}/drawer", profile, values, page
            ),
            "show": values.get("show"),
            "search": skill_search(profile, values),
            "tracker_url": address("/tracker", profile, {}, 1),
        }

    def tiles(
        me: Visit, profile: ProfileChoice, values: Mapping[str, str], now: datetime
    ) -> list[Tile]:
        """A tile replaces the filters, so its list has as many jobs as its number, with those
        that were applied to or skipped and are not shown; the country and the sort stay. "From
        inbox" is there for everybody who ever got such jobs."""
        counts = job_counts(me.engine, profile.id, now, values.get("region"))
        stays = {k: v for k, v in values.items() if k in ("region", "sort")}
        filters = {k: v for k, v in values.items() if k not in stays}
        return [
            Tile(
                name,
                label,
                icon,
                getattr(counts, name),
                address("/", profile, wanted | stays, 1),
                filters == wanted,
            )
            for name, label, icon, wanted in TILES
            if name != "found" or counts.checked
        ]

    def picks(
        me: Visit, profile: ProfileChoice, values: Mapping[str, str], page: int, now: datetime
    ) -> dict[str, object]:
        """The best new jobs that are still to be looked at. Only above the whole list: with a
        filter the person is after something else."""
        found: list[RankedJob] = []
        if page == 1 and not values.keys() - {"region", "sort"}:
            wanted = JobFilter(
                region=values.get("region"), min_score=PICK_SCORE, max_age_days=RECENT_DAYS
            )
            best = ranked_jobs(me.engine, profile.id, wanted, now, 1, PAGE_SIZE).jobs
            found = [job for job in best if job.decision is None][:MAX_PICKS]
        return {
            "picks": found,
            "pick_fits": job_fits(me.engine, profile.id, [job.posting_id for job in found]),
        }

    def find_card(me: Visit, posting_id: str) -> JobCard | None:
        key = _posting_id(posting_id)
        return job_card(me.engine, me.profile.id, key) if me.profile and key is not None else None

    def drawer(me: Visit, profile: ProfileChoice, card: JobCard) -> dict[str, object]:
        posting_id = card.job.posting_id
        return {
            "card": card,
            "job": card.job,
            "note": find_note(me.engine, profile.id, posting_id),
            "board_check": board_check(me.engine, profile.id, posting_id),
            "note_url": address(f"/jobs/{posting_id}/note", profile, {}, 1),
            "note_length": MAX_LENGTH,
        }

    @router.get("/", response_class=HTMLResponse)
    def job_list(request: Request, me: Visit = Depends(visit)) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """The best open postings for one profile, with filters. ``job`` opens its drawer."""
        params = request.query_params
        profiles, profile = me.profiles, me.profile
        if profile is None:
            return no_profile(request, me)

        *filters, sort = selects = _selects(profile, params)
        values = _chosen(profile, selects, params)
        chips = [
            Chip(
                _chip_text(s.name, s.selected, dict(s.options)[s.selected]),
                address("/", profile, {k: v for k, v in values.items() if k != s.name}, 1),
            )
            for s in filters
            if s.selected
        ]
        now = clock()
        result = ranked_jobs(
            me.engine,
            profile.id,
            _job_filter(values),
            now,
            _page_number(params.get("page", "")),
            PAGE_SIZE,
        )

        def url(page: int) -> str:
            return address("/", profile, values, page)

        partial = request.headers.get("HX-Request") == "true"
        opened = None if partial else find_card(me, params.get("job", ""))
        if opened and opened.job.hidden:
            opened = None
        return templates.TemplateResponse(
            request,
            "_results.html" if partial else "jobs.html",
            {
                **helpers,
                "profiles": profiles,
                "profile": profile,
                "selects": filters,
                "sort": sort,
                "chips": chips,
                "tiles": tiles(me, profile, values, now),
                **picks(me, profile, values, result.page, now),
                "greeting": greeting(now),
                "confirmed": "confirmed" in params,
                "partial": partial,
                "clear_url": address(
                    "/", profile, {k: v for k, v in values.items() if k in ("region", "sort")}, 1
                ),
                "parts": score_parts(me.engine, profile.id, [j.posting_id for j in result.jobs]),
                "fits": job_fits(me.engine, profile.id, [j.posting_id for j in result.jobs]),
                "job_skills": named_skills(me.engine, [j.posting_id for j in result.jobs]),
                "work_rules": rules_of_jobs(
                    me.engine,
                    {*profile.regions, values.get("region", "")},
                    [j.posting_id for j in result.jobs]
                    + ([opened.job.posting_id] if opened else []),
                ),
                "result": result,
                "list_region": values.get("region"),
                "countries_off": countries_off(profile),
                "drawer": drawer(me, profile, opened) if opened else None,
                "first_rank": (result.page - 1) * PAGE_SIZE + 1,
                "url": url,
                **links(profile, values, result.page),
                **tailor_links(
                    me.engine,
                    profile,
                    [j.posting_id for j in result.jobs]
                    + ([opened.job.posting_id] if opened else []),
                    now,
                    values.get("region"),
                ),
                "now": now,
            },
            headers=HEADERS | ({"HX-Push-Url": url(result.page)} if partial else {}),
        )

    @router.get("/skills/suggest")
    def suggest(request: Request, q: str = "", me: Visit = Depends(visit)) -> Response:  # pyright: ignore[reportUnusedFunction]
        """Skills for what is typed, with how many jobs of the list have each: what the text
        names exactly ("r", "k8s"), then what starts with it, then what contains it. The most
        jobs come first in each."""
        profile = me.profile
        if profile is None:
            raise HTTPException(404)
        index = default_index()
        found = index.containing(q[:50])
        region = list_region(profile, request.query_params)
        counts = skill_counts(me.engine, profile.id, [s.name for s in found], clock(), region)
        meant = index.find(q)
        ranked = sorted(
            found,
            key=lambda s: (
                s != meant,
                not s.starts_with(q),
                -counts.get(s.name, 0),
                s.name.casefold(),
            ),
        )
        return JSONResponse(
            [
                {"skill": s.name, "category": s.category, "jobs": counts.get(s.name, 0)}
                for s in ranked[:MAX_SUGGESTIONS]
            ],
            headers=HEADERS,
        )

    @router.get("/jobs/{posting_id}", response_class=HTMLResponse)
    def job(request: Request, posting_id: str, me: Visit = Depends(visit)) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """One posting with its score explained. The list's filters come along for Back."""
        params = request.query_params
        profiles, profile = me.profiles, me.profile
        if profile is None:
            return no_profile(request, me)

        values = _chosen(profile, _selects(profile, params), params)
        number = _page_number(params.get("page", ""))
        page = {
            "profiles": profiles,
            "profile": profile,
            "list_region": values.get("region"),
            "back": address("/", profile, values, number),
            **links(profile, values, number),
        }
        key = _posting_id(posting_id)
        card = job_card(me.engine, profile.id, key) if key is not None else None
        if card is None or card.job.hidden:
            page["closed"] = card.job if card else None
            return templates.TemplateResponse(
                request, "no_job.html", page, status_code=404, headers=HEADERS
            )
        return templates.TemplateResponse(
            request,
            "job.html",
            {
                **helpers,
                **page,
                **tailor_links(
                    me.engine,
                    profile,
                    [card.job.posting_id],
                    clock(),
                    clicked_region(request.query_params),
                ),
                "card": card,
                "job": card.job,
                "work_rules": rules_of_jobs(
                    me.engine, {*profile.regions, values.get("region", "")}, [card.job.posting_id]
                ),
                "board_check": board_check(me.engine, profile.id, card.job.posting_id),
                "tailored": find_tailored(me.engine, profile.id, card.job.posting_id),
                "pdf_url": address(f"/jobs/{card.job.posting_id}/resume.pdf", profile, {}, 1),
                **chat_part(me.engine, profile, card.job.posting_id, clock()),
                "role_resume": find_role_resume(me.engine, profile.id, card.job.posting_id),
                "role_pdf_url": address(
                    f"/jobs/{card.job.posting_id}/role-resume.pdf", profile, {}, 1
                ),
                "now": clock(),
            },
            headers=HEADERS,
        )

    @router.get("/jobs/{posting_id}/drawer", response_class=HTMLResponse)
    def job_drawer(request: Request, posting_id: str, me: Visit = Depends(visit)) -> HTMLResponse:  # pyright: ignore[reportUnusedFunction]
        """What the list shows beside itself when a job is clicked."""
        params = request.query_params
        profile = me.profile
        card = find_card(me, posting_id)
        if profile is None or card is None or card.job.hidden:
            raise HTTPException(404)
        values = _chosen(profile, _selects(profile, params), params)
        return templates.TemplateResponse(
            request,
            "_drawer.html",
            {
                **helpers,
                **links(profile, values, _page_number(params.get("page", ""))),
                **drawer(me, profile, card),
                "work_rules": rules_of_jobs(
                    me.engine, {*profile.regions, values.get("region", "")}, [card.job.posting_id]
                ),
                **tailor_links(
                    me.engine,
                    profile,
                    [card.job.posting_id],
                    clock(),
                    clicked_region(request.query_params),
                ),
                "now": clock(),
            },
            headers=HEADERS,
        )

    @router.post("/jobs/{posting_id}/note", dependencies=[Depends(own_page_only)])
    def note(  # pyright: ignore[reportUnusedFunction]
        request: Request,
        posting_id: str,
        text: Annotated[str, Form()] = "",
        me: Visit = Depends(visit),
    ) -> Response:
        """Save the person's own note on a job."""
        profile = me.profile
        card = find_card(me, posting_id)
        if profile is None or card is None:
            raise HTTPException(404)
        try:
            save_note(me.engine, profile.id, card.job.posting_id, text, clock())
        except ValueError as err:
            raise HTTPException(422, str(err)) from err
        if request.headers.get("HX-Request") != "true":  # no JavaScript: load the page again
            back = address("/", profile, {"job": str(card.job.posting_id)}, 1)
            return RedirectResponse(back, 303, HEADERS)
        return HTMLResponse("Saved", headers=HEADERS)

    @router.get("/jobs/{posting_id}/resume.pdf")
    def resume_pdf(posting_id: str, me: Visit = Depends(visit)) -> Response:  # pyright: ignore[reportUnusedFunction]
        """The resume tailored to this job, made from the bank as it is now."""
        profile = me.profile
        key = _posting_id(posting_id)
        found = find_tailored(me.engine, profile.id, key) if profile and key is not None else None
        if found is None:
            raise HTTPException(404, "no tailored resume for this job")
        if found.resume is None:
            raise HTTPException(
                409,
                "your experience bank changed and this resume no longer matches it: "
                "tailor it again",
            )
        return Response(
            render(found.resume),
            media_type="application/pdf",
            headers=HEADERS | {"Content-Disposition": f'inline; filename="{found.filename}"'},
        )

    @router.get("/jobs/{posting_id}/role-resume.pdf")
    def role_resume_pdf(posting_id: str, me: Visit = Depends(visit)) -> Response:  # pyright: ignore[reportUnusedFunction]
        """The resume tailored to this job with a role's prompt pack (JOB-71)."""
        profile = me.profile
        key = _posting_id(posting_id)
        found = (
            find_role_resume(me.engine, profile.id, key) if profile and key is not None else None
        )
        if found is None or not found.ok:
            raise HTTPException(404, "no role-tailored resume for this job")
        return Response(
            render_role(found.resume, found.pages or 2, found.style),
            media_type="application/pdf",
            headers=HEADERS | {"Content-Disposition": f'inline; filename="{found.filename}"'},
        )

    # Before the next route, which takes every other POST under a job.
    knocks = Limiter(SIGN_IN_TRIES, SIGN_IN_WITHIN)

    def not_too_often(request: Request) -> None:
        """For the pages before a sign-in: looking is free, trying is not."""
        path = request.url.path
        tries = request.method == "POST" and path != "/sign-out"
        if not tries and not path.startswith("/sign-in/google"):
            return
        if not knocks.count(client_of(request.scope), clock().timestamp()):
            log.warning("sign-in was refused: too many tries from one computer")
            raise HTTPException(429, "too many tries; wait 15 minutes", headers=HEADERS)

    knocking = [Depends(not_too_often)]
    router.include_router(sign_in_router(system, templates, clock, google), dependencies=knocking)
    router.include_router(password_router(system, templates, clock, post), dependencies=knocking)
    router.include_router(second_step_router(system, templates, clock), dependencies=knocking)
    router.include_router(users_router(system, templates, clock, post))
    router.include_router(agent_router(system, templates, clock))
    router.include_router(mailbox_router(system, templates, clock))
    router.include_router(start_router(system, templates, clock))
    router.include_router(tailor_router(system, templates, clock))
    router.include_router(chat_router(system, templates, clock))

    @router.post("/jobs/{posting_id}/{action}", dependencies=[Depends(own_page_only)])
    def act(request: Request, posting_id: str, action: str, me: Visit = Depends(visit)) -> Response:  # pyright: ignore[reportUnusedFunction]
        """Save, skip, applied or undo; or closed and reopen. An action that no longer fits the
        job, such as from an old tab, changes nothing; the answer shows the job as it is now."""
        params = request.query_params
        profile = me.profile
        key = _posting_id(posting_id)
        if profile is None or key is None or action not in (*ACTIONS, "closed", "reopen"):
            raise HTTPException(404)
        before = job_card(me.engine, profile.id, key)
        if before is None:
            raise HTTPException(404)
        now = clock()
        toast = None
        if action in ("closed", "reopen"):  # for everyone, so not with the person's engine
            changed = say_closed(system, key, now) if action == "closed" else say_open(system, key)
        else:
            changed = decide(me.engine, profile.id, key, cast("Action", action), now)
        if changed and params.get("back"):
            toast = Toast("Undone")
        elif changed and action == "closed":
            toast = Toast("Marked as closed", "reopen")
        elif changed and action == "reopen":
            toast = Toast("Back in the list")
        elif changed and (says := TOASTS.get((action, before.job.decision))):
            toast = Toast(*says)

        values = _chosen(profile, _selects(profile, params), params)
        number = _page_number(params.get("page", ""))
        view = params.get("view")
        in_list = view in ("row", "drawer")
        if request.headers.get("HX-Request") != "true":  # no JavaScript: load the page again
            path = "/" if in_list else f"/jobs/{key}"
            opened = {"job": str(key)} if view == "drawer" else {}
            return RedirectResponse(address(path, profile, values | opened, number), 303, HEADERS)
        card = job_card(me.engine, profile.id, key)
        if card is None:
            raise HTTPException(404)
        role = values.get("role")
        related = role is not None and role_match(card.job.title, role) == "related"
        return templates.TemplateResponse(
            request,
            {"row": "_row.html", "drawer": "_drawer_row.html"}.get(view or "", "_decision.html"),
            {
                **helpers,
                **links(profile, values, number),
                **tailor_links(me.engine, profile, [key], now, clicked_region(params)),
                "job": replace(card.job, related=related),
                "parts": {key: card.parts},
                "fits": job_fits(me.engine, profile.id, [key]),
                "toast": toast,
                "job_skills": named_skills(me.engine, [key]),
                "work_rules": rules_of_jobs(
                    me.engine, {*profile.regions, values.get("region", "")}, [key]
                ),
                "now": now,
                # the list's numbers change with the click too
                "tiles": tiles(me, profile, values, now) if in_list else None,
                **(picks(me, profile, values, number, now) if in_list else {}),
            },
            headers=HEADERS,
        )

    router.include_router(add_router(system, templates, clock))
    router.include_router(tracker_router(system, templates, clock))
    return router
