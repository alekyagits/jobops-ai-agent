"""A profile's recent open postings, best first (R6.1, JOB-45, JOB-67).

The final score is the agent score when there is one, else the pre-score; both are 0-100
with the same weights. Filters hide postings, they never change a score.

The list and "Found" are for what is still to be done: postings that were skipped or applied to
are left out (JOB-164). The saved, applied and skipped views show everything with that decision,
however old (JOB-47). "Applied" includes every later stage; "interviewing" is that stage alone.
A closed job is in no view unless the person applied to it (JOB-166). "Found" has the
open jobs of the board check, however old (JOB-158).

How many jobs there are depends on the country, never on what one person did (JOB-163): the
ones left out still count, and ``JobPage`` says how many were ``applied`` to and ``skipped``.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import (
    ColumnElement,
    Engine,
    Exists,
    and_,
    case,
    distinct,
    exists,
    func,
    select,
    true,
)
from sqlalchemy.orm import Session

from jobops.db.models import (
    PERSONAL_SOURCES,
    AgentScore,
    Application,
    JobSkill,
    Posting,
    PostingSource,
    Prescore,
    Profile,
)
from jobops.decisions import is_shown, is_skipped
from jobops.postings.area import own_regions
from jobops.postings.lifecycle import MISSES_TO_CLOSE
from jobops.postings.location import place_labels
from jobops.profiles import WEB, editable
from jobops.scoring.listed import (
    for_regions,
    in_list,
    is_listed,
    max_age_days,
    not_elsewhere,
    posted,
    sources_of,
)
from jobops.scoring.rules import role_match

type Show = Literal["found", "saved", "applied", "interviewing", "skipped"]
type Match = Literal["all", "any"]
type Sort = Literal["newest", "company"]

#: What was decided about the jobs that stay in the list of open jobs.
TO_DO = (None, "saved")


@dataclass(frozen=True)
class ProfileChoice:
    id: int
    slug: str
    roles: tuple[str, ...]
    cities: tuple[str, ...]
    regions: tuple[str, ...] = ()  # of those cities
    on_web: bool = False  # its details are kept here, not in a file
    editable: bool = False  # "My details" shows this one
    name: str = ""  # of the person


@dataclass(frozen=True)
class JobFilter:
    """``None`` means any. ``role`` is a target role, ``city`` a city of the profile. The jobs
    that are only related to the role come after all that are the role itself.

    ``region`` is the country of the list, and views of what the person decided leave out what
    is in the list of another country. Without it, open postings are in the profile's own
    countries, and decided ones are shown wherever they are."""

    role: str | None = None
    region: str | None = None  # a name in jobops.regions
    city: str | None = None
    work_mode: str | None = None
    experience: int | Literal["unknown"] | None = None  # years a person has, or not stated
    min_score: int | None = None
    max_age_days: int | None = None
    show: Show | None = None  # None: recent open postings
    sort: Sort | None = None  # None: best score first
    skills: tuple[str, ...] = ()  # names in job_skills, each once
    match: Match = "all"  # "any": one is enough, and the most matches come first


@dataclass(frozen=True)
class RankedJob:
    posting_id: int
    title: str
    company: str
    locations: tuple[str, ...]
    work_mode: str
    experience_min: float | None
    experience_max: float | None
    apply_url: str
    posted_at: datetime  # when we first saw it, if the source gives no date
    score: float
    by_agent: bool
    closed: bool
    sources: tuple[str, ...]  # who lists it; "manual" when added by hand
    decision: str | None  # a tracker stage, "skipped" or nothing yet
    decided_at: datetime | None  # when the tracker stage was reached
    related: bool = False  # only close to the role that was asked for

    @property
    def done(self) -> bool:
        """Skipped, or applied to and any later stage: no longer in the list of open jobs."""
        return self.decision not in TO_DO

    @property
    def hidden(self) -> bool:
        """Closed, and not applied to: shown nowhere. ``jobops.decisions.is_shown`` in Python."""
        return self.closed and self.decision in (None, "saved", "skipped")

    @property
    def unlisted(self) -> bool:
        """On no board: added by hand or from the inbox. So a person may say that it is closed."""
        return bool(self.sources) and set(self.sources) <= set(PERSONAL_SOURCES)


@dataclass(frozen=True)
class JobPage:
    jobs: tuple[RankedJob, ...]
    page: int  # from 1; the last page when a later one was asked for
    pages: int
    matching: int  # with the hidden ones
    applied: int  # of those, not shown because of an application at any stage
    skipped: int  # of those, not shown because they were skipped
    related: int  # how many of those are only close to the role
    total: int  # postings in this view, before filters
    max_age_days: int  # older postings are left out

    @property
    def hidden(self) -> int:
        return self.applied + self.skipped


@dataclass(frozen=True)
class JobCounts:
    """How many jobs a view has, without other filters. The first two are the same for everyone
    who sees these jobs; the others are the person's own."""

    new: int  # posted in the last 24 hours and open
    found: int  # by the board check, open
    saved: int
    applied: int  # and every later stage
    interviewing: int
    checked: bool  # the board check has reported jobs to this person, whatever became of them


def list_profiles(engine: Engine, user_id: int) -> list[ProfileChoice]:
    """A user's profiles by slug, with the fake ``example`` last."""
    with Session(engine) as s:
        rows = s.scalars(
            select(Profile)
            .where(Profile.user_id == user_id)
            .order_by(Profile.slug == "example", Profile.slug)
        ).all()
        mine = editable(rows)
        return [
            ProfileChoice(
                id=p.id,
                slug=p.slug,
                roles=tuple(p.target_roles),
                cities=tuple(dict.fromkeys(str(loc["city"]) for loc in p.locations)),
                regions=own_regions(p.locations),
                on_web=p.source_file == WEB,
                editable=p is mine,
                name=p.name,
            )
            for p in rows
        ]


def _in_regions(s: Session, profile_id: int, region: str | None) -> ColumnElement[bool]:
    """Postings in this region; without one, in the countries of this profile."""
    if region is not None:
        return in_list(region)
    locations = s.scalar(select(Profile.locations).where(Profile.id == profile_id))
    return for_regions(own_regions(locations or ()))


def job_counts(
    engine: Engine, profile_id: int, now: datetime, region: str | None = None
) -> JobCounts:
    """The numbers above the list. Each equals ``matching`` of ``ranked_jobs`` for that view."""
    new = is_listed(now) & (posted() >= now - timedelta(days=1))
    with Session(engine) as s:
        new &= _in_regions(s, profile_id, region)
        here = not_elsewhere(region) if region is not None else true()
        row = s.execute(
            select(
                func.count().filter(new),
                func.count().filter(here & _is_found(profile_id)),
                func.count().filter(here & (Application.state == "saved")),
                func.count().filter(here & (Application.state != "saved")),
                func.count().filter(here & (Application.state == "interviewing")),
                _from_inbox(profile_id),
            )
            .select_from(Prescore)
            .join(Posting, Posting.id == Prescore.posting_id)
            .outerjoin(Application, _tracked(profile_id))
            .where(Prescore.profile_id == profile_id, is_shown(profile_id))
        ).one()
    return JobCounts(*row)


def _from_inbox(profile_id: int) -> Exists:
    """A listing from the inbox for the person of this profile, whoever's folder it came from."""
    person = select(Profile.user_id).where(Profile.id == profile_id).scalar_subquery()
    return exists().where(PostingSource.source == "inbox", PostingSource.added_by == person)


def _is_found(profile_id: int) -> ColumnElement[bool]:
    """An open job of the board check (JOB-158), whatever the person decided. The check looked at
    it lately, so its age does not matter."""
    reported = _from_inbox(profile_id).where(
        PostingSource.posting_id == Posting.id, PostingSource.missed_runs < MISSES_TO_CLOSE
    )
    return and_(reported.correlate(Posting), Posting.status != "closed")


def skill_counts(
    engine: Engine,
    profile_id: int,
    skills: Collection[str],
    now: datetime,
    region: str | None = None,
) -> dict[str, int]:
    """How many jobs of the unfiltered list have each skill. A skill no job has is left out."""
    with Session(engine) as s:
        rows = s.execute(
            select(JobSkill.skill, func.count())
            .join(Posting, Posting.id == JobSkill.job_id)
            .join(Prescore, Prescore.posting_id == Posting.id)
            .where(
                JobSkill.skill.in_(skills),
                Prescore.profile_id == profile_id,
                is_listed(now),
                _in_regions(s, profile_id, region),
            )
            .group_by(JobSkill.skill)
        )
        return {skill: n for skill, n in rows}


def _tracked(profile_id: int) -> ColumnElement[bool]:
    return and_(Application.posting_id == Posting.id, Application.profile_id == profile_id)


def ranked_jobs(
    engine: Engine, profile_id: int, wanted: JobFilter, now: datetime, page: int, size: int
) -> JobPage:
    """One page of a profile's open postings, highest final score first unless sorted."""
    score = func.coalesce(AgentScore.total, Prescore.total)
    skipped = is_skipped(profile_id)
    in_view: ColumnElement[bool]
    match wanted.show:
        case None:
            in_view = is_listed(now)
        case "skipped":
            in_view = skipped
        case "found":
            in_view = _is_found(profile_id)
        case "saved":
            in_view = Application.state == "saved"
        case "applied":  # and every later stage
            in_view = Application.state != "saved"
        case "interviewing":
            in_view = Application.state == "interviewing"
    view: list[ColumnElement[bool]] = [
        Prescore.profile_id == profile_id,
        in_view,
        is_shown(profile_id),
    ]
    where = list(view)
    tracked = _tracked(profile_id)
    best = (score.desc(), posted().desc(), Posting.id)
    match wanted.sort:
        case None:
            order = best
        case "newest":
            order = (posted().desc(), score.desc(), Posting.id)
        case "company":
            order = (func.lower(Posting.company_name), *best)
    if wanted.city is not None:
        where.append(Posting.locations.overlap(list(place_labels(wanted.city))))
    if wanted.work_mode is not None:
        where.append(Posting.work_mode == wanted.work_mode)
    if wanted.experience == "unknown":
        where.append(Posting.experience_min.is_(None) & Posting.experience_max.is_(None))
    elif wanted.experience is not None:  # the job's range includes these years
        where.append(Posting.experience_min.is_not(None) | Posting.experience_max.is_not(None))
        where.append(func.coalesce(Posting.experience_min, 0) <= wanted.experience)
        where.append(
            Posting.experience_max.is_(None) | (Posting.experience_max >= wanted.experience)
        )
    if wanted.min_score is not None:
        where.append(score >= wanted.min_score)
    if wanted.max_age_days is not None:
        where.append(posted() >= now - timedelta(days=wanted.max_age_days))

    # How many of the wanted skills each job has.
    matches = (
        select(JobSkill.job_id, func.count(distinct(JobSkill.skill)).label("n"))
        .where(JobSkill.skill.in_(wanted.skills))
        .group_by(JobSkill.job_id)
    )
    if wanted.match == "all":
        matches = matches.having(func.count(distinct(JobSkill.skill)) == len(wanted.skills))
    matches = matches.subquery()
    if wanted.skills:
        where.append(Posting.id == matches.c.job_id)
        if wanted.sort is None:
            order = (matches.c.n.desc(), *best)

    with Session(engine) as s:
        here: ColumnElement[bool] = true()
        if wanted.show is None:
            here = _in_regions(s, profile_id, wanted.region)
        elif wanted.region is not None:
            here = not_elsewhere(wanted.region)
        view.append(here)
        where.append(here)
        total = s.scalar(
            select(func.count())
            .select_from(Prescore)
            .join(Posting, Posting.id == Prescore.posting_id)
            .outerjoin(Application, tracked)
            .where(*view)
        )
        rows: list[Any] = list(
            s.execute(
                select(
                    Posting.id,
                    Posting.title,
                    Posting.company_name,
                    Posting.locations,
                    Posting.work_mode,
                    Posting.experience_min,
                    Posting.experience_max,
                    Posting.apply_url,
                    posted().label("posted"),
                    score.label("score"),
                    AgentScore.id.is_not(None).label("by_agent"),
                    Posting.status,
                    case((skipped, "skipped"), else_=Application.state).label("decision"),
                    Application.changed_at,
                )
                .join(Prescore, Prescore.posting_id == Posting.id)
                .outerjoin(
                    AgentScore,
                    (AgentScore.posting_id == Posting.id)
                    & (AgentScore.profile_id == Prescore.profile_id),
                )
                .outerjoin(Application, tracked)
                .where(*where)
                .order_by(*order)
            )
        )
    # Roles are matched in Python, with the same title rules as the pre-score.
    related: list[Any] = []
    if wanted.role is not None:
        fit = {title: role_match(title, wanted.role) for title in {r.title for r in rows}}
        related = [r for r in rows if fit[r.title] == "related"]
        rows = [r for r in rows if fit[r.title] == "exact"] + related
    close = {r.id for r in related}
    matching = len(rows)
    applied = skips = 0
    if wanted.show in (None, "found"):
        skips = sum(r.decision == "skipped" for r in rows)
        rows = [r for r in rows if r.decision in TO_DO]
        applied = matching - skips - len(rows)

    pages = max(1, -(-len(rows) // size))
    page = min(max(1, page), pages)
    shown = rows[(page - 1) * size : page * size]
    with Session(engine) as s:
        sources = sources_of(s, [r.id for r in shown])
    return JobPage(
        jobs=tuple(
            RankedJob(
                posting_id=r.id,
                title=r.title,
                company=r.company_name,
                locations=tuple(r.locations),
                work_mode=r.work_mode,
                experience_min=r.experience_min,
                experience_max=r.experience_max,
                apply_url=r.apply_url,
                posted_at=r.posted,
                score=float(r.score),
                by_agent=r.by_agent,
                closed=r.status == "closed",
                sources=sources.get(r.id, ()),
                decision=r.decision,
                decided_at=r.changed_at,
                related=r.id in close,
            )
            for r in shown
        ),
        page=page,
        pages=pages,
        matching=matching,
        applied=applied,
        skipped=skips,
        related=len(related),
        total=total or 0,
        max_age_days=max_age_days(),
    )
