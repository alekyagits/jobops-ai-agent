"""A saved tailored resume, ready to show or print (R9, JOB-53).

The PDF is made when it is asked for and never stored, so no personal file is left behind.
The lines are checked against the bank again each time: after a bank entry is removed or
changed, a resume that no longer traces to the bank gets no PDF until it is tailored again.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from jobops.db.models import ExperienceEntry, Posting, Profile, TailoredOutput
from jobops.profiles import ResumeDetails
from jobops.resume import Resume, build
from jobops.resume_style import Style, style_for
from jobops.tailoring import TailoredResult, trace_problems


@dataclass(frozen=True)
class Traced:
    """A line and the text of the bank entries it names."""

    text: str
    sources: tuple[str, ...]


@dataclass(frozen=True)
class Tailored:
    resume: Resume | None  # None when it no longer traces to the bank
    problems: tuple[str, ...]
    notes: tuple[str, ...]
    lines: tuple[Traced, ...]  # the summary and bullets, in the model's order
    missing: tuple[str, ...]  # contact details the profile does not have
    model: str
    created_at: datetime
    filename: str
    style: Style  # of the job's country


def find_tailored(engine: Engine, profile_id: int, posting_id: int) -> Tailored | None:
    with Session(engine) as s:
        row = s.execute(
            select(TailoredOutput, Profile, Posting.company_name, Posting.locations)
            .join(Profile, Profile.id == TailoredOutput.profile_id)
            .join(Posting, Posting.id == TailoredOutput.posting_id)
            .where(TailoredOutput.profile_id == profile_id, Posting.id == posting_id)
        ).one_or_none()
        if row is None:
            return None
        output, profile, company, places = row
        style = style_for(places, profile.locations)
        bank = s.scalars(
            select(ExperienceEntry).where(ExperienceEntry.profile_id == profile_id)
        ).all()
        result = TailoredResult.model_validate(output.content)
        details = ResumeDetails.model_validate(profile.resume)
        problems = trace_problems(result, bank)
        texts = {e.entry_id: e.text for e in bank}
        return Tailored(
            resume=None if problems else _resume(result, profile.name, details, bank, style),
            problems=tuple(problems),
            notes=tuple(line.text for line in result.notes),
            lines=tuple(
                Traced(line.text, tuple(texts[i] for i in line.bank_ids if i in texts))
                for place, line in result.lines()
                if place.startswith(("summary.", "sections."))
            ),
            missing=tuple(f for f in ("email", "phone", "education") if not getattr(details, f)),
            model=output.model,
            created_at=output.created_at,
            filename=f"{ascii_name(profile.name)}-{ascii_name(company)}.pdf",
            style=style,
        )


def _resume(
    result: TailoredResult,
    name: str,
    details: ResumeDetails,
    bank: Sequence[ExperienceEntry],
    style: Style,
) -> Resume:
    return build(
        name,
        details,
        bank,
        {section.entry_id: [b.text for b in section.bullets] for section in result.sections},
        [line.text for line in result.skills],
        [line.text for line in result.summary],
        style,
    )


def ascii_name(text: str) -> str:
    """Safe in a file name and a header: ``José & Co.`` -> ``Jose-Co``."""
    plain = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^A-Za-z0-9]+", "-", plain).strip("-")[:60] or "resume"
