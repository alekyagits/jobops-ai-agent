"""A saved role-tailored resume, ready to show (JOB-71)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from jobops.db.models import Posting, Profile, RoleResume
from jobops.resume_style import Style, style_for
from jobops.role_tailoring.prompts import LABELS, role_of
from jobops.tailored import ascii_name


@dataclass(frozen=True)
class SavedRoleResume:
    role: str  # as people say it, such as "DevOps"
    ok: bool  # False: the model made no resume, and ``extras`` says why
    resume: dict[str, Any]
    extras: dict[str, Any]
    pages: int | None
    model: str
    created_at: datetime
    filename: str
    style: Style  # of the country it was made for


def find_role_resume(engine: Engine, profile_id: int, posting_id: int) -> SavedRoleResume | None:
    with Session(engine) as s:
        row = s.execute(
            select(
                RoleResume,
                Profile.name,
                Profile.locations,
                Posting.company_name,
                Posting.locations,
            )
            .join(Profile, Profile.id == RoleResume.profile_id)
            .join(Posting, Posting.id == RoleResume.posting_id)
            .where(RoleResume.profile_id == profile_id, RoleResume.posting_id == posting_id)
        ).one_or_none()
        if row is None:
            return None
        saved, name, own, company, places = row
        return SavedRoleResume(
            role=LABELS[role_of(saved.role)],
            ok=saved.status == "ok",
            resume=saved.resume,
            extras=saved.extras,
            pages=saved.pages,
            model=saved.model,
            created_at=saved.created_at,
            filename=f"{ascii_name(name)}-{ascii_name(company)}-{saved.role}.pdf",
            style=style_for(places, own, saved.region),
        )
