"""Clicks on "Tailor resume" and how far each has got (JOB-79, ADR 0009).

The web app cannot call an agent, so a click is saved as a ``tailor_request``. The helper
(``jobops.tailor_helper``) takes the oldest one waiting, and the agent it starts saves the
resume through the MCP server as always.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Literal, cast

from sqlalchemy import Engine, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import BaseResume, Posting, Profile, RoleResume, TailoredOutput, TailorRequest
from jobops.decisions import is_shown
from jobops.llm import UnknownTask
from jobops.profiles import ResumeDetails
from jobops.resume_style import style_for
from jobops.role_tailoring.job import RoleTailorJob, task_key
from jobops.role_tailoring.prompts import LABELS, Role, guess_role, role_of
from jobops.scoring.agent import find_open_posting

#: The longest the helper lets an agent work on one resume.
TIME_LIMIT = timedelta(minutes=15)
#: The helper looks every few seconds, so a request that waits longer has no helper.
PICKED_UP_WITHIN = timedelta(seconds=20)
#: A role without a base resume may use that of a close one.
CLOSE_ROLES: dict[Role, tuple[Role, ...]] = {
    "developer": ("software_engineer",),
    "software_engineer": ("developer",),
    "sre": ("devops",),
    "devops": ("sre",),
}
STOPPED = "The helper stopped before the resume was finished."

type State = Literal["waiting", "working", "done", "failed"]


class CannotTailor(ValueError):
    """Why a click cannot be accepted, in words for the person."""


@dataclass(frozen=True)
class Progress:
    state: State
    problem: str | None = None
    no_helper: bool = False  # waiting, and nothing is picking it up

    @property
    def active(self) -> bool:
        return self.state in ("waiting", "working")


@dataclass(frozen=True)
class Task:
    """One request the helper has taken."""

    id: int
    profile: str
    posting_id: int
    role: str
    started_at: datetime
    #: When the resume it will replace was made
    before: datetime | None


def pick_role(s: Session, profile_id: int, title: str) -> Role:
    """The role the title suggests, or a close one if only that has a base resume."""
    role: Role = guess_role(title) or "software_engineer"
    have = set(s.scalars(select(BaseResume.role).where(BaseResume.profile_id == profile_id)))
    for close in (role, *CLOSE_ROLES.get(role, ())):
        if have & {close}:
            return close
    return role


def request(
    engine: Engine,
    profile_id: int,
    posting_id: int,
    now: datetime,
    region: str | None = None,
    pages: int | None = None,
) -> None:
    """Ask for a resume in the format of ``region``, or of the job's country without one, and
    on ``pages`` pages, or as many as the profile says.
    A second click while one is under way changes nothing."""
    with Session(engine) as s:
        slug = s.scalars(select(Profile.slug).where(Profile.id == profile_id)).one()
        try:
            role = pick_role(s, profile_id, find_open_posting(s, str(posting_id)).title)
            # Fails here, not minutes later, without a base resume or a prompt file.
            job, key = RoleTailorJob(engine, slug), task_key(posting_id, role)
            job.instructions_for(key)
            job.context(key)
        except UnknownTask as exc:
            raise CannotTailor(str(exc)) from exc
        row = insert(TailorRequest).values(
            profile_id=profile_id,
            posting_id=posting_id,
            role=role,
            state="waiting",
            region=region,
            pages=pages,
            requested_at=now,
        )
        s.execute(
            row.on_conflict_do_update(
                index_elements=["profile_id", "posting_id"],
                set_={
                    "role": row.excluded.role,
                    "state": "waiting",
                    "problem": None,
                    "region": row.excluded.region,
                    "pages": row.excluded.pages,
                    "requested_at": row.excluded.requested_at,
                    "started_at": None,
                },
                where=TailorRequest.state.in_(("done", "failed"))
                | ((TailorRequest.state == "working") & (TailorRequest.started_at < _dead(now))),
            )
        )
        s.commit()


def progress(
    engine: Engine, profile_id: int, posting_ids: Sequence[int], now: datetime
) -> dict[int, Progress]:
    """How far each job's resume is. A job nobody asked one for is left out."""
    if not posting_ids:
        return {}
    with Session(engine) as s:
        made = s.scalars(
            select(RoleResume.posting_id).where(
                RoleResume.profile_id == profile_id,
                RoleResume.posting_id.in_(posting_ids),
                RoleResume.status == "ok",
            )
        )
        found = {posting_id: Progress("done") for posting_id in made}
        busy = s.scalar(
            select(TailorRequest.id)
            .where(TailorRequest.state == "working", TailorRequest.started_at >= _dead(now))
            .limit(1)
        )
        for r in s.scalars(
            select(TailorRequest).where(
                TailorRequest.profile_id == profile_id, TailorRequest.posting_id.in_(posting_ids)
            )
        ):
            if r.state == "done":
                continue  # what counts is the resume
            if r.state == "working" and r.started_at is not None and r.started_at < _dead(now):
                found[r.posting_id] = Progress("failed", STOPPED)
            else:
                waited = now - r.requested_at > PICKED_UP_WITHIN
                found[r.posting_id] = Progress(
                    cast("State", r.state),
                    r.problem,
                    no_helper=r.state == "waiting" and waited and busy is None,
                )
    return found


def lengths(engine: Engine, profile_id: int, posting_ids: Sequence[int]) -> dict[int, int]:
    """The number of pages each job's resume was last asked for, or else the profile's."""
    with Session(engine) as s:
        usual = s.scalars(select(Profile.resume).where(Profile.id == profile_id)).one()
        found = dict.fromkeys(posting_ids, ResumeDetails.model_validate(usual).pages)
        asked = select(TailorRequest.posting_id, TailorRequest.pages).where(
            TailorRequest.profile_id == profile_id,
            TailorRequest.posting_id.in_(posting_ids),
            TailorRequest.pages.is_not(None),
        )
        return found | {posting_id: pages for posting_id, pages in s.execute(asked) if pages}


def take(engine: Engine, now: datetime) -> Task | None:
    """The oldest request that waits, now marked as being worked on."""
    with Session(engine) as s:
        row = s.execute(
            select(TailorRequest, Profile.slug)
            .join(Profile, Profile.id == TailorRequest.profile_id)
            .where(TailorRequest.state == "waiting")
            .order_by(TailorRequest.requested_at, TailorRequest.id)
            .limit(1)
            .with_for_update(of=TailorRequest, skip_locked=True)
        ).one_or_none()
        if row is None:
            return None
        found, slug = row
        found.state, found.started_at = "working", now
        task = Task(
            found.id,
            slug,
            found.posting_id,
            found.role,
            now,
            _made_at(s, found.profile_id, found.posting_id),
        )
        s.commit()
        return task


def finish(engine: Engine, task: Task, problem: str | None) -> bool:
    """Record the end of a task. Without a new resume it failed, whatever the agent said."""
    with Session(engine) as s:
        row = s.scalar(
            select(TailorRequest)
            .where(
                TailorRequest.id == task.id,
                TailorRequest.state == "working",
                TailorRequest.started_at == task.started_at,
            )
            .with_for_update()
        )
        if row is None:  # given up on and asked for again in the meantime
            return False
        made = _made_at(s, row.profile_id, row.posting_id)
        saved = made is not None and made != task.before
        if saved and not _is_ok(s, row.profile_id, row.posting_id):
            saved, problem = False, "The model made no resume. The job's page says why."
        row.state = "done" if saved else "failed"
        row.problem = None if saved else (problem or "The agent ended without saving a resume.")
        s.commit()
        return saved


@dataclass(frozen=True)
class SavedResume:
    posting_id: int
    title: str
    company: str
    closed: bool
    kind: str  # the role, or "Experience bank" for one made without a base resume
    path: str  # of the PDF, under the job
    ok: bool
    pages: int | None
    made_at: datetime
    format: str = ""  # such as "US format"


def saved_resumes(engine: Engine, profile_id: int) -> list[SavedResume]:
    """Every tailored resume of a profile, newest first."""
    posting = (Posting.id, Posting.title, Posting.company_name, Posting.status)
    with Session(engine) as s:
        by_role: Sequence[Any] = s.execute(
            select(
                *posting,
                RoleResume.role,
                RoleResume.status.label("outcome"),
                RoleResume.pages,
                RoleResume.created_at,
                RoleResume.region,
                Posting.locations,
                Profile.locations.label("own"),
            )
            .join(RoleResume, RoleResume.posting_id == Posting.id)
            .join(Profile, Profile.id == RoleResume.profile_id)
            .where(RoleResume.profile_id == profile_id, is_shown(profile_id))
        ).all()
        by_bank: Sequence[Any] = s.execute(
            select(*posting, TailoredOutput.created_at)
            .join(TailoredOutput, TailoredOutput.posting_id == Posting.id)
            .where(TailoredOutput.profile_id == profile_id, is_shown(profile_id))
        ).all()
    found = [
        SavedResume(
            r.id,
            r.title,
            r.company_name,
            r.status == "closed",
            LABELS[role_of(r.role)],
            "role-resume.pdf",
            r.outcome == "ok",
            r.pages,
            r.created_at,
            style_for(r.locations, r.own, r.region).label,
        )
        for r in by_role
    ] + [
        SavedResume(
            r.id,
            r.title,
            r.company_name,
            r.status == "closed",
            "Experience bank",
            "resume.pdf",
            True,
            None,
            r.created_at,
        )
        for r in by_bank
    ]
    return sorted(found, key=lambda r: r.made_at, reverse=True)


def open_requests(engine: Engine, profile_id: int) -> list[tuple[int, str, str, str | None]]:
    """Id, title, company and chosen country of the jobs whose resume is not made yet, oldest
    click first."""
    with Session(engine) as s:
        return [
            (r.id, r.title, r.company_name, r.region)
            for r in s.execute(
                select(Posting.id, Posting.title, Posting.company_name, TailorRequest.region)
                .join(TailorRequest, TailorRequest.posting_id == Posting.id)
                .where(
                    TailorRequest.profile_id == profile_id,
                    TailorRequest.state != "done",
                    is_shown(profile_id),
                )
                .order_by(TailorRequest.requested_at)
            )
        ]


def _dead(now: datetime) -> datetime:
    """Work started before this is over: the helper's own time limit has passed."""
    return now - TIME_LIMIT - timedelta(minutes=1)


def _made_at(s: Session, profile_id: int, posting_id: int) -> datetime | None:
    return s.scalar(
        select(RoleResume.created_at).where(
            RoleResume.profile_id == profile_id, RoleResume.posting_id == posting_id
        )
    )


def _is_ok(s: Session, profile_id: int, posting_id: int) -> bool:
    return (
        s.scalar(
            select(RoleResume.status).where(
                RoleResume.profile_id == profile_id, RoleResume.posting_id == posting_id
            )
        )
        == "ok"
    )
