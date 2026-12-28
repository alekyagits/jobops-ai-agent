"""Facts a person tells the chat, on their way into the experience bank (JOB-144).

A fact is a skill, or one point of a job or project the bank has. The agent only suggests it.
JobOps checks that the person themself wrote about it, so that a job description cannot put a
skill into their data. It is saved when they apply the change it came with.

The draft behind My details gets the fact too: confirming that page makes the bank equal to the
draft, so a fact missing there would be deleted.
"""

from __future__ import annotations

import copy
import hashlib
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from jobops.db.models import ExperienceEntry, Onboarding, Profile
from jobops.details import LONGEST, MOST
from jobops.postings.skills import canonical_skill, extract_skills
from jobops.profiles import FROM_CHAT, editable
from jobops.role_tailoring.guards import numbers

LONGEST_SKILL = 60
MOST_AT_ONCE = 10
SECTION = "New in your experience bank"


class CannotSave(ValueError):
    """Why a fact cannot be saved, in words for the person."""


@dataclass(frozen=True)
class Fact:
    kind: str  # "skill" or "point"
    text: str
    parent: str | None = None  # the entry id of the job or project of a point

    def as_json(self) -> dict[str, str | None]:
        return {"kind": self.kind, "text": self.text, "parent": self.parent}


def read(value: object) -> list[Fact]:
    """The facts as the agent, or a saved proposal, has them. ``ValueError`` says what is wrong."""
    rows = cast(list[object], value) if isinstance(value, list) else None
    if rows is None or len(rows) > MOST_AT_ONCE:
        raise ValueError(f"facts must be a list of at most {MOST_AT_ONCE}")
    found: list[Fact] = []
    for i, row in enumerate(rows):
        data = cast(dict[str, Any], row) if isinstance(row, dict) else {}
        kind, text, parent = data.get("kind"), data.get("text"), data.get("parent")
        if kind not in ("skill", "point") or not isinstance(text, str):
            raise ValueError(f"facts.{i}: needs kind (skill or point) and text")
        text = " ".join("".join(c if c.isprintable() else " " for c in text).split())
        text = text.lstrip("•* ")
        if kind == "skill" and (not text or len(text) > LONGEST_SKILL or "," in text):
            raise ValueError(f"facts.{i}: a skill is one short name, without a comma")
        if kind == "point" and (not text or len(text) > LONGEST["points"]):
            raise ValueError(f"facts.{i}: a point has 1 to {LONGEST['points']} characters")
        if kind == "point" and not isinstance(parent, str):
            raise ValueError(f"facts.{i}: a point needs parent, the id of its job or project")
        found.append(Fact(kind, text, cast(str, parent) if kind == "point" else None))
    return list(dict.fromkeys(found))


def _key(text: str) -> str:
    return " ".join(text.casefold().split())


def _skill(name: str) -> str:
    return _key(canonical_skill(name) or name)


def missing(facts: Sequence[Fact], bank: Sequence[ExperienceEntry]) -> list[Fact]:
    """The facts that the bank does not have yet."""
    skills = {_skill(e.text) for e in bank if e.kind == "skill"}
    points = {(e.parent_entry_id, _key(e.text)) for e in bank if e.kind == "bullet"}
    return [
        f
        for f in facts
        if (_skill(f.text) not in skills if f.kind == "skill" else True)
        and (f.parent, _key(f.text)) not in points
    ]


def problems(facts: Sequence[Fact], bank: Sequence[ExperienceEntry], said: str) -> list[str]:
    """What the person did not say themself, and points without a place in the bank."""
    parents = {e.entry_id for e in bank if e.kind in ("role", "project")}
    told = {_key(s) for s in extract_skills(said)}
    known = told | {_skill(s) for e in bank for s in ([e.text] if e.kind == "skill" else e.skills)}
    found: list[str] = []
    for f in facts:
        if f.kind == "skill":
            if _skill(f.text) not in told and not _names(said, f.text):
                found.append(f"facts: the person did not say that they know {f.text!r}")
            continue
        if f.parent not in parents:
            found.append(f"facts: {f.parent!r} is not a role or project in data_bank")
        extra = [s for s in extract_skills(f.text) if _key(s) not in known]
        extra += sorted(numbers(f.text) - numbers(said))
        if extra:
            found.append(f"facts: the person did not say {', '.join(extra)}")
    return found


def _names(said: str, name: str) -> bool:
    return bool(re.search(rf"(?<![\w]){re.escape(name)}(?![\w+#])", said, re.I))


def entries(facts: Sequence[Fact], profile_id: int) -> list[ExperienceEntry]:
    """The facts as entries of the bank, not saved yet."""
    return [
        ExperienceEntry(
            profile_id=profile_id,
            entry_id=FROM_CHAT
            + hashlib.sha256(f"{f.kind}\n{f.parent}\n{_key(f.text)}".encode()).hexdigest()[:12],
            kind="skill" if f.kind == "skill" else "bullet",
            parent_entry_id=f.parent,
            text=f.text,
            skills=[] if f.kind == "skill" else list(extract_skills(f.text)),
            details={"level": "working"} if f.kind == "skill" else {},
        )
        for f in facts
    ]


def lines(facts: Sequence[Fact], bank: Sequence[ExperienceEntry]) -> list[str]:
    """What the person reads before they apply it."""
    names = {e.entry_id: e.details.get("company") or e.text for e in bank}
    return [
        f"Skill: {f.text}" if f.kind == "skill" else f"{names.get(f.parent or '')}: {f.text}"
        for f in facts
    ]


def save(s: Session, profile_id: int, facts: Sequence[Fact]) -> bool:
    """Put the facts into the bank and into the draft of My details. False when the bank has
    them all. The caller commits."""
    profile = s.get_one(Profile, profile_id)
    # The same lock, and the same order, as details.confirm
    saved = s.scalar(
        select(Onboarding)
        .where(Onboarding.user_id == profile.user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    bank = s.scalars(select(ExperienceEntry).where(ExperienceEntry.profile_id == profile_id)).all()
    new = missing(facts, bank)
    if not new:
        return False
    by_id = {e.entry_id: e for e in bank}
    if any(f.kind == "point" and f.parent not in by_id for f in new):
        raise CannotSave("The job or project of a new point is no longer in your details.")
    mine = editable(s.scalars(select(Profile).where(Profile.user_id == profile.user_id)))
    if saved is not None and saved.draft is not None and mine is not None and mine.id == profile_id:
        # Not a new ``updated_at``: this is in use already, so there is nothing to confirm
        saved.draft = _with(saved.draft, new, by_id)
    added = entries(new, profile_id)
    s.add_all(added)
    # Scores are made again when this changes
    content = "\n".join([profile.content_sha256, *(e.entry_id for e in added)])
    profile.content_sha256 = hashlib.sha256(content.encode()).hexdigest()
    s.flush()
    return True


def _with(
    draft: dict[str, Any], facts: Sequence[Fact], bank: dict[str, ExperienceEntry]
) -> dict[str, Any]:
    draft = copy.deepcopy(draft)
    for f in facts:
        if f.kind == "skill":
            rows, most = draft["skills"], MOST["skills"]
        else:
            rows, most = _points(draft, bank[f.parent or ""]), MOST["points"]
        if _key(f.text) in {_key(x) for x in rows}:
            continue
        if len(rows) >= most:
            raise CannotSave(f"My details is full there: it holds {most}. Remove something first.")
        rows.append(f.text)
    return draft


def _points(draft: dict[str, Any], parent: ExperienceEntry) -> list[str]:
    """The points of this job or project in the draft."""
    if parent.kind == "role":
        want = [parent.text, parent.details.get("company") or "", parent.details.get("start") or ""]
        block, fields = "jobs", ("title", "company", "start")
    else:
        want, block, fields = [parent.text], "projects", ("name",)
    for row in draft[block]:
        if [_key(row[f]) for f in fields] == [_key(w) for w in want]:
            return row["points"]
    raise CannotSave(
        "My details has changes that you have not confirmed yet. Confirm them there first, then "
        "apply this."
    )
