"""The application tracker: which stage each job is at, and when it got there (R8.1, JOB-49).

``application`` holds the current stage and ``application_event`` every change that led to
it. ``change_stage`` is the only code that writes either one, so the two always agree.

A job enters the tracker as saved or applied, and ``MOVES`` says where it can go next. Moves
back exist to correct a slip, or for a company that returns after a rejection; they are
recorded like any other. Dropping a saved job (``jobops.decisions``) removes its history too.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal, cast

from sqlalchemy import Engine, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import Application, ApplicationEvent

type Stage = Literal["saved", "applied", "interviewing", "offer", "rejected", "withdrawn"]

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


def move(engine: Engine, profile_id: int, posting_id: int, to: Stage, now: datetime) -> bool:
    """Move a job to a stage. False when ``MOVES`` does not allow it; nothing changes then."""
    with Session(engine) as s:
        moved = change_stage(s, profile_id, posting_id, to, now)
        s.commit()
    return moved


def change_stage(s: Session, profile_id: int, posting_id: int, to: Stage, now: datetime) -> bool:
    """``move`` inside the caller's transaction. The stage it is already at is no change."""
    if to in FIRST:
        entered = s.scalar(
            insert(Application)
            .values(
                profile_id=profile_id,
                posting_id=posting_id,
                state=to,
                created_at=now,
                changed_at=now,
            )
            .on_conflict_do_nothing(constraint="uq_application_profile_id_posting_id")
            .returning(Application.id)
        )
        if entered is not None:
            s.add(ApplicationEvent(application_id=entered, to_state=to, at=now))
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
    s.add(ApplicationEvent(application_id=app.id, from_state=app.state, to_state=to, at=now))
    app.state, app.changed_at = to, now
    return True


def history(engine: Engine, profile_id: int, posting_id: int) -> list[Change]:
    """Every change of a tracked job, oldest first. Empty when it is not tracked."""
    with Session(engine) as s:
        events = s.scalars(
            select(ApplicationEvent)
            .join(Application, Application.id == ApplicationEvent.application_id)
            .where(Application.profile_id == profile_id, Application.posting_id == posting_id)
            .order_by(ApplicationEvent.id)
        )
        return [
            Change(cast("Stage | None", e.from_state), cast("Stage", e.to_state), e.at)
            for e in events
        ]
