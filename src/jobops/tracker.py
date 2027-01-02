"""The application tracker: which stage each job is at, and when it got there (R8.1, JOB-49).

``application`` holds the current stage and ``application_event`` every change that led to
it. ``enter`` and ``change_stage`` are the only code that writes either one, so the two
always agree.

A job enters the tracker as saved or applied, and ``MOVES`` says where it can go next. Moves
back exist to correct a slip, or for a company that returns after a rejection; they are
recorded like any other. Dropping a saved job (``jobops.decisions``) removes its history too.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, cast
from zoneinfo import ZoneInfo

from sqlalchemy import Engine, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import Application, ApplicationEvent, Posting, Profile
from jobops.scoring.listed import sources_of

type Stage = Literal["saved", "applied", "interviewing", "offer", "rejected", "withdrawn"]

#: The steps forward; rejected and withdrawn end the way, wherever it got to.
STEPS: tuple[Stage, ...] = ("saved", "applied", "interviewing", "offer")
#: Stages a job can enter the tracker at.
FIRST: tuple[Stage, ...] = ("saved", "applied")
#: Stage -> the stages it can move to, the usual next step first.
MOVES: dict[Stage, tuple[Stage, ...]] = {
    "saved": ("applied",),
    "applied": ("interviewing", "offer", "rejected", "withdrawn", "saved"),
    "interviewing": ("offer", "rejected", "withdrawn", "applied"),
    "offer": ("rejected", "withdrawn", "interviewing"),
    "rejected": ("applied", "interviewing", "offer"),
    "withdrawn": ("applied", "interviewing", "offer"),
}


@dataclass(frozen=True)
class Change:
    """One line of a job's history. ``before`` is None when it entered the tracker."""

    before: Stage | None
    after: Stage
    at: datetime
    from_email: bool = False  # accepted from a company's email (JOB-120)


@dataclass(frozen=True)
class TrackedJob:
    """A job in the tracker, with its history oldest first."""

    posting_id: int
    title: str
    company: str
    closed: bool
    stage: Stage
    since: datetime
    changes: tuple[Change, ...]
    followed_up: datetime | None = None  # the last time they asked the company
    sources: tuple[str, ...] = ()  # who lists it

    @property
    def furthest(self) -> Stage:
        """The furthest step it got to. A move back corrects it; an ending does not."""
        steps: list[Stage] = [c.after for c in self.changes if c.after in STEPS]
        return steps[-1] if steps else "saved"

    @property
    def applied_at(self) -> datetime | None:
        """When the application was sent. Going back to saved takes it back; a company that
        returns after a rejection does not make it a new one."""
        sent: datetime | None = None
        for change in self.changes:
            if change.after == "saved":
                sent = None
            elif sent is None:
                sent = change.at
        return sent


def move(engine: Engine, profile_id: int, posting_id: int, to: Stage, now: datetime) -> bool:
    """Move a job to a stage. False when ``MOVES`` does not allow it; nothing changes then."""
    with Session(engine) as s:
        moved = change_stage(s, profile_id, posting_id, to, now)
        s.commit()
    return moved


def enter(s: Session, profile_id: int, posting_id: int, stage: Stage, now: datetime) -> bool:
    """Put a job in the tracker. False, and no change, when it is already there at any stage."""
    entered = s.scalar(
        insert(Application)
        .values(
            profile_id=profile_id,
            posting_id=posting_id,
            state=stage,
            created_at=now,
            changed_at=now,
        )
        .on_conflict_do_nothing(constraint="uq_application_profile_id_posting_id")
        .returning(Application.id)
    )
    if entered is None:
        return False
    s.add(ApplicationEvent(application_id=entered, to_state=stage, at=now))
    return True


def change_stage(
    s: Session,
    profile_id: int,
    posting_id: int,
    to: Stage,
    now: datetime,
    job_email_id: int | None = None,
) -> bool:
    """``move`` inside the caller's transaction. The stage it is already at is no change."""
    if to in FIRST and enter(s, profile_id, posting_id, to, now):
        return True
    # The lock makes two changes at once follow each other instead of both reading the old stage.
    app = s.scalars(
        select(Application)
        .where(Application.profile_id == profile_id, Application.posting_id == posting_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).one_or_none()
    if app is None or to not in MOVES[cast("Stage", app.state)]:
        return False
    s.add(
        ApplicationEvent(
            application_id=app.id,
            from_state=app.state,
            to_state=to,
            at=now,
            job_email_id=job_email_id,
        )
    )
    app.state, app.changed_at = to, now
    return True


def tracked_jobs(engine: Engine, profile_id: int) -> list[TrackedJob]:
    """Everything in a profile's tracker, the latest change first. Without jobs that closed before
    the person applied (JOB-166)."""
    with Session(engine) as s:
        events = s.scalars(
            select(ApplicationEvent)
            .join(Application, Application.id == ApplicationEvent.application_id)
            .where(Application.profile_id == profile_id)
            .order_by(ApplicationEvent.id)
        )
        changes: dict[int, list[Change]] = defaultdict(list)
        for e in events:
            changes[e.application_id].append(
                Change(
                    cast("Stage | None", e.from_state),
                    cast("Stage", e.to_state),
                    e.at,
                    from_email=e.job_email_id is not None,
                )
            )
        rows = s.execute(
            select(Application, Posting.title, Posting.company_name, Posting.status)
            .join(Posting, Posting.id == Application.posting_id)
            .where(
                Application.profile_id == profile_id,
                (Posting.status != "closed") | (Application.state != "saved"),
            )
            .order_by(Application.changed_at.desc(), Application.id.desc())
        ).all()
        sources = sources_of(s, [app.posting_id for app, *_ in rows])
        return [
            TrackedJob(
                posting_id=app.posting_id,
                title=title,
                company=company,
                closed=status == "closed",
                stage=cast("Stage", app.state),
                since=app.changed_at,
                changes=tuple(changes[app.id]),
                followed_up=app.followed_up_at,
                sources=sources.get(app.posting_id, ()),
            )
            for app, title, company, status in rows
        ]


def furthest(jobs: Iterable[TrackedJob], step: Stage) -> int:
    """How many jobs got to this step or past it, whatever became of them."""
    return sum(STEPS.index(job.furthest) >= STEPS.index(step) for job in jobs)


#: Stages at which the company has to answer, and after how many days it is time to ask.
WAITING: tuple[Stage, ...] = ("applied", "interviewing")
FOLLOW_UP_DAYS = 14


def days_since(when: datetime, now: datetime, zone: ZoneInfo) -> int:
    """Whole days by the calendar of this time zone: yesterday evening is 1."""
    return (now.astimezone(zone).date() - when.astimezone(zone).date()).days


def needs_follow_up(
    job: TrackedJob, now: datetime, zone: ZoneInfo, heard: datetime | None = None
) -> bool:
    """Whether nothing has happened for ``FOLLOW_UP_DAYS``. ``heard`` is the last email of the
    company that says more than that the application arrived."""
    if job.stage not in WAITING:
        return False
    last = max(at for at in (job.since, job.followed_up, heard) if at)
    return days_since(last, now, zone) >= FOLLOW_UP_DAYS


def follow_up(engine: Engine, profile_id: int, posting_id: int, now: datetime) -> bool:
    """Remember that the person asked. False when the job is not waiting for an answer."""
    with Session(engine) as s:
        found = s.scalar(
            update(Application)
            .where(
                Application.profile_id == profile_id,
                Application.posting_id == posting_id,
                Application.state.in_(WAITING),
            )
            .values(followed_up_at=now)
            .returning(Application.id)
        )
        s.commit()
    return found is not None


#: The highest weekly goal, as the database allows it.
MAX_GOAL = 99


def week_start(now: datetime, zone: ZoneInfo) -> datetime:
    """Monday at midnight, by the calendar of this time zone."""
    local = now.astimezone(zone)
    monday = local.date() - timedelta(days=local.weekday())
    return datetime(monday.year, monday.month, monday.day, tzinfo=zone)


def sent_since(jobs: Iterable[TrackedJob], start: datetime) -> int:
    """How many applications were sent since then, whatever became of them."""
    return sum(job.applied_at is not None and job.applied_at >= start for job in jobs)


def weekly_goal(engine: Engine, profile_id: int) -> int | None:
    with Session(engine) as s:
        return s.scalar(select(Profile.weekly_goal).where(Profile.id == profile_id))


def set_weekly_goal(engine: Engine, profile_id: int, goal: int | None) -> None:
    """``None`` removes it."""
    if goal is not None and not 1 <= goal <= MAX_GOAL:
        raise ValueError(f"a weekly goal is a number from 1 to {MAX_GOAL}")
    with Session(engine) as s:
        s.execute(update(Profile).where(Profile.id == profile_id).values(weekly_goal=goal))
        s.commit()
