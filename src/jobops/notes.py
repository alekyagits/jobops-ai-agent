"""A person's own notes on a job (JOB-76). A job with a note is never cleaned up.

Notes are separate from the decision buttons: undo and skip leave them alone.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Engine, delete, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import JobNote

MAX_LENGTH = 10_000


def find_note(engine: Engine, profile_id: int, posting_id: int) -> str:
    """The note, or an empty string."""
    with Session(engine) as s:
        note = s.scalar(
            select(JobNote.text).where(
                JobNote.profile_id == profile_id, JobNote.posting_id == posting_id
            )
        )
    return note or ""


def save_note(engine: Engine, profile_id: int, posting_id: int, text: str, now: datetime) -> None:
    """Replace the note. A blank one is removed, so it no longer keeps the job."""
    text = text.replace("\r\n", "\n").replace("\0", "")
    if len(text) > MAX_LENGTH:
        raise ValueError(f"a note has at most {MAX_LENGTH} characters")
    with Session(engine) as s:
        if text.strip():
            row = insert(JobNote).values(
                profile_id=profile_id, posting_id=posting_id, text=text, changed_at=now
            )
            s.execute(
                row.on_conflict_do_update(
                    index_elements=["profile_id", "posting_id"],
                    set_={"text": row.excluded.text, "changed_at": row.excluded.changed_at},
                )
            )
        else:
            s.execute(
                delete(JobNote).where(
                    JobNote.profile_id == profile_id, JobNote.posting_id == posting_id
                )
            )
        s.commit()
