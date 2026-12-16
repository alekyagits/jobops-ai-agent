"""What a person decided about a posting: save, skip or applied (R6.3, R11, JOB-47).

* **save** and **applied** put the posting in the tracker (``application``).
* **skip** hides it from the job list and from agent scoring.
* **undo** takes a save or a skip back.

Each decision is also an eval label, since it answers the same question: save and applied
mean good (would apply), skip means bad. Undo removes the label again. Tracker and label
change in one transaction.

An application that is already sent is never dropped by a click on skip or undo; save
turns "applied" back into "saved" to correct a slip. Later stages (interviewing, offer and
so on) belong to the tracker and are left alone here.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, get_args

from sqlalchemy import ColumnElement, Engine, delete, exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import Application, EvalLabel, Posting
from jobops.evals import store_labels

type Action = Literal["save", "skip", "applied", "undo"]
ACTIONS: tuple[str, ...] = get_args(Action.__value__)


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

        label = EvalLabel.profile_id == profile_id, EvalLabel.fingerprint == posting.fingerprint
        old = s.execute(select(EvalLabel.label, EvalLabel.note).where(*label)).one_or_none()
        if action == "undo":
            if state is None and (old is None or old.label != "bad"):
                return False  # nothing to undo; a label from a spreadsheet stays
            s.execute(delete(Application).where(*mine))
            s.execute(delete(EvalLabel).where(*label))
        else:
            if action == "skip":
                s.execute(delete(Application).where(*mine))
            else:
                _track(s, profile_id, posting_id, "saved" if action == "save" else action, now)
            verdict = "bad" if action == "skip" else "good"
            store_labels(
                s, profile_id, {posting.fingerprint: (verdict, old.note if old else None)}, now
            )
        s.commit()
    return True


def _track(s: Session, profile_id: int, posting_id: int, state: str, now: datetime) -> None:
    """Create or move the tracker entry; repeating the same state keeps its date."""
    stmt = insert(Application).values(
        profile_id=profile_id, posting_id=posting_id, state=state, created_at=now, changed_at=now
    )
    s.execute(
        stmt.on_conflict_do_update(
            constraint="uq_application_profile_id_posting_id",
            set_={"state": stmt.excluded.state, "changed_at": stmt.excluded.changed_at},
            where=Application.state != stmt.excluded.state,
        )
    )
