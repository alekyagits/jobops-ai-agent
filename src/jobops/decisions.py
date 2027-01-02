"""What a person decided about a posting: save, skip or applied (R6.3, R11, JOB-47).

* **save** and **applied** put the posting in the tracker (``application``).
* **skip** hides it from the job list and from agent scoring.
* **undo** takes a save or a skip back.
* **retract** takes back a click on applied that was the first thing done with the job, in the
  minutes after it (JOB-135).

Each decision is also an eval label, since it answers the same question: save and applied
mean good (would apply), skip means bad. Undo removes the label again. Tracker and label
change in one transaction.

Otherwise an application that is already sent is never dropped, not by skip or undo; save
turns "applied" back into "saved" to correct a slip. Later stages (interviewing, offer and
so on) belong to ``jobops.tracker`` and are left alone here. Skip and undo remove a saved job
from the tracker together with its history.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal, get_args

from sqlalchemy import ColumnElement, Engine, delete, exists, func, select
from sqlalchemy.orm import Session

from jobops.db.models import Application, ApplicationEvent, EvalLabel, Posting
from jobops.evals import store_labels
from jobops.tracker import change_stage

type Action = Literal["save", "skip", "applied", "undo", "retract"]
ACTIONS: tuple[str, ...] = get_args(Action.__value__)
#: How long a job marked applied by mistake can be taken out of the tracker again.
RETRACT_FOR = timedelta(minutes=10)


def is_skipped(profile_id: int) -> ColumnElement[bool]:
    """For a query on ``Posting``: labelled bad, and not in the tracker."""
    labelled_bad = exists().where(
        EvalLabel.profile_id == profile_id,
        EvalLabel.fingerprint == Posting.fingerprint,
        EvalLabel.label == "bad",
    )
    tracked = exists().where(
        Application.profile_id == profile_id, Application.posting_id == Posting.id
    )
    # Only Posting comes from the outer query, which may itself join Application.
    return labelled_bad.correlate(Posting) & ~tracked.correlate(Posting)


def is_shown(profile_id: int) -> ColumnElement[bool]:
    """For a query on ``Posting``: a closed job is shown nowhere (JOB-166), except one the person
    applied to. That one is part of the record of their applications."""
    applied = exists().where(
        Application.profile_id == profile_id,
        Application.posting_id == Posting.id,
        Application.state != "saved",
    )
    return (Posting.status != "closed") | applied.correlate(Posting)


def decide(engine: Engine, profile_id: int, posting_id: int, action: Action, now: datetime) -> bool:
    """Apply an action. False when it does not fit the current stage; nothing changes then."""
    with Session(engine) as s:
        posting = s.get_one(Posting, posting_id)
        mine = (Application.profile_id == profile_id, Application.posting_id == posting_id)
        state = s.scalar(select(Application.state).where(*mine).with_for_update())
        if state not in (None, "saved", "applied"):
            return False
        if state == "applied" and action in ("skip", "undo"):
            return False
        if action == "retract" and not _just_applied(s, profile_id, posting_id, now):
            return False

        label = EvalLabel.profile_id == profile_id, EvalLabel.fingerprint == posting.fingerprint
        old = s.execute(select(EvalLabel.label, EvalLabel.note).where(*label)).one_or_none()
        if action in ("undo", "retract"):
            if state is None and (old is None or old.label != "bad"):
                return False  # nothing to undo; a label from a spreadsheet stays
            s.execute(delete(Application).where(*mine))
            s.execute(delete(EvalLabel).where(*label))
        else:
            if action == "skip":
                s.execute(delete(Application).where(*mine))
            else:
                stage = "saved" if action == "save" else "applied"
                change_stage(s, profile_id, posting_id, stage, now)
            verdict = "bad" if action == "skip" else "good"
            store_labels(
                s, profile_id, {posting.fingerprint: (verdict, old.note if old else None)}, now
            )
        s.commit()
    return True


def _just_applied(s: Session, profile_id: int, posting_id: int, now: datetime) -> bool:
    """Marked applied a moment ago, and never at another stage."""
    found = s.execute(
        select(Application.changed_at, func.count(ApplicationEvent.id))
        .join(ApplicationEvent, ApplicationEvent.application_id == Application.id)
        .where(
            Application.profile_id == profile_id,
            Application.posting_id == posting_id,
            Application.state == "applied",
        )
        .group_by(Application.id)
    ).one_or_none()
    return found is not None and found[1] == 1 and now - found[0] <= RETRACT_FOR
