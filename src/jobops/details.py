"""The details a person checked on the web, and the profile made from them (JOB-126).

The check page starts with a draft (``jobops.resume_reading``). The draft is kept between
visits, and only ``confirm`` turns it into a profile: the same ``ProfileSpec``, bank and
resume details that a profile file holds, checked by the same rules. So scoring and tailoring
do not know where a profile came from.

The base resume that tailoring starts from is written from the confirmed details, not taken
from the upload: what the person removed must not come back in an application.

Everything goes through the engine of one person. ``make profiles`` leaves these profiles
alone, and this module leaves those of files alone.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from pydantic import ValidationError
from sqlalchemy import Engine, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import BaseResume, Onboarding, Profile, User
from jobops.postings.skills import extract_skills
from jobops.profiles import (
    WEB,
    ExperienceBank,
    ProfileSpec,
    ResumeDetails,
    sync_bank,
)
from jobops.resume import period
from jobops.resume_reading import Draft, families, read_details
from jobops.role_tailoring.prompts import ROLES

WEIGHTS = {"role_fit": 30, "skills": 30, "experience": 20, "location": 15, "freshness": 5}
#: The blocks that can repeat, with their fields
BLOCKS = {
    "jobs": ("title", "company", "start", "end", "said", "points"),
    "projects": ("name", "url", "points"),
    "education": ("degree", "school", "start", "end", "note"),
}
LINES = ("points", "links", "skills", "other_roles", "certifications")
TEXTS = ("name", "email", "phone", "location", "summary", "years_from", "years_to")
MOST = {
    "jobs": 20,
    "projects": 20,
    "education": 10,
    "points": 30,
    "links": 10,
    "skills": 150,
    "other_roles": 10,
    "certifications": 30,
}
LONGEST = {"name": 200, "summary": 2000, "points": 600}
LONG = 300
_MONTH = re.compile(r"(?:19|20)\d\d-(?:0[1-9]|1[0-2])")


class NotReady(ValueError):
    """The details cannot be used yet. ``problems`` maps a field to what is wrong with it."""

    def __init__(self, problems: dict[str, str]) -> None:
        self.problems = problems
        super().__init__("; ".join(f"{k}: {v}" for k, v in problems.items()))


def _line(value: str, longest: int = LONG) -> str:
    text = " ".join("".join(c if c.isprintable() else " " for c in value).split())
    return text[:longest]


def from_form(form: Mapping[str, list[str]]) -> Draft:
    """The page's fields. A repeated block is written ``jobs-0-title``."""

    def one(name: str, key: str) -> str:
        return _line((form.get(name) or [""])[0], LONGEST.get(key, LONG))

    def many(name: str, key: str) -> list[str]:
        text = (form.get(name) or [""])[0]
        lines = re.split(r"[\n,]" if key == "skills" else r"\n", text)
        cleaned = [re.sub(r"^[•*]\s*", "", _line(x, LONGEST.get(key, LONG))) for x in lines]
        return list(dict.fromkeys(x for x in cleaned if x))[: MOST[key]]

    draft: Draft = {name: one(name, name) for name in TEXTS}
    draft |= {name: many(name, name) for name in LINES if name != "points"}
    draft["roles"] = [name for name in families() if name in form.get("roles", [])]
    draft["sponsorship"] = "sponsorship" in form
    for block, fields in BLOCKS.items():
        numbers = {
            int(m.group(1)) for key in form if (m := re.fullmatch(rf"{block}-(\d{{1,3}})-\w+", key))
        }
        draft[block] = [
            {f: (many if f in LINES else one)(f"{block}-{n}-{f}", f) for f in fields}
            for n in sorted(numbers)[: MOST[block]]
        ]
    return draft


def add_block(draft: Draft, block: str) -> int:
    """An empty job, project or education at the end; returns its number."""
    if len(draft[block]) < MOST[block]:
        draft[block].append({f: [] if f in LINES else "" for f in BLOCKS[block]})
    return len(draft[block]) - 1


def _filled(rows: Iterable[Draft]) -> list[tuple[int, Draft]]:
    """Blocks with something in them; an empty one is not a mistake."""
    return [(n, row) for n, row in enumerate(rows) if any(v for k, v in row.items() if k != "said")]


# --- from the details to a profile ------------------------------------------------------


@dataclass(frozen=True)
class Checked:
    name: str
    target_roles: list[str]
    years: tuple[float, float]
    resume: ResumeDetails
    bank: ExperienceBank
    text: str  # the base resume


@dataclass
class _Problems:
    found: dict[str, str] = field(default_factory=dict[str, str])

    def need(self, value: str, name: str, words: str) -> None:
        if not value:
            self.found[name] = words

    def months(self, name: str, row: Draft, today: date, needed: bool) -> None:
        start, end = row["start"], row["end"]
        if needed:
            self.need(start, f"{name}-start", "Add the month you started.")
        for key, value in (("start", start), ("end", end)):
            if value and not _MONTH.fullmatch(value):
                self.found[f"{name}-{key}"] = "Write the month like 2025-01."
        if f"{name}-start" in self.found or f"{name}-end" in self.found:
            return
        if start and start > f"{today:%Y-%m}":
            self.found[f"{name}-start"] = "This month is still to come."
        elif start and end and end < start:
            self.found[f"{name}-end"] = "This is before the start."


def _id(kind: str, *content: str) -> str:
    """The same for the same content, so an id never comes to mean something else."""
    text = "\n".join(" ".join(c.casefold().split()) for c in content)
    return f"{kind}-{hashlib.sha256(text.encode()).hexdigest()[:12]}"


def _bullets(points: Iterable[str], parent: str) -> list[dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for text in points:
        name = _id("b", parent, text)
        found.setdefault(name, {"id": name, "text": text, "skills": list(extract_skills(text))})
    return list(found.values())


def check(draft: Draft, today: date) -> Checked:
    """The details as a profile holds them. Raises ``NotReady`` with every problem."""
    p = _Problems()
    p.need(draft["name"], "name", "Add your name.")
    roles = list(dict.fromkeys([*draft["roles"], *draft["other_roles"]]))
    p.need("x" if roles else "", "roles", "Pick at least one role.")
    p.need("x" if draft["skills"] else "", "skills", "Add at least one skill.")
    if draft["email"] and not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", draft["email"]):
        p.found["email"] = "This is not an email address."
    links = [x if re.match(r"https?://", x, re.I) else f"https://{x}" for x in draft["links"]]
    if any(not re.fullmatch(r"https?://[^\s/]+\.\S+", x, re.I) for x in links):
        p.found["links"] = "Write one web address per line, like https://example.com/me."
    years: list[float] = []
    for name in ("years_from", "years_to"):
        value = draft[name].replace(",", ".")
        if re.fullmatch(r"\d{1,2}(?:\.\d)?", value) and float(value) <= 50:
            years.append(float(value))
        else:
            p.found[name] = "Write a number of years from 0 to 50."
    if len(years) == 2 and years[0] > years[1]:
        p.found["years_to"] = "This is less than the first number."

    bank: dict[str, list[dict[str, Any]]] = {"roles": [], "projects": [], "skills": []}
    seen: set[str] = set()
    for n, job in _filled(draft["jobs"]):
        at = f"jobs-{n}"
        p.need(job["title"], f"{at}-title", "Add your job title.")
        p.need(job["company"], f"{at}-company", "Add the company.")
        p.months(at, job, today, needed=True)
        role_id = _id("role", job["title"], job["company"], job["start"])
        if role_id in seen:
            p.found.setdefault(f"{at}-title", "This job is listed twice.")
        seen.add(role_id)
        bank["roles"].append(
            {
                "id": role_id,
                "title": job["title"],
                "company": job["company"],
                "start": job["start"],
                "end": job["end"] or "present",
                "bullets": _bullets(job["points"], role_id),
            }
        )
    for n, project in _filled(draft["projects"]):
        at, url = f"projects-{n}", project["url"]
        p.need(project["name"], f"{at}-name", "Add the project's name.")
        if url and not re.match(r"https?://", url, re.I):
            url = f"https://{url}"
        if url and not re.fullmatch(r"https?://[^\s/]+\.\S+", url, re.I):
            p.found[f"{at}-url"] = "Write a web address, like https://example.com/me."
        project_id = _id("proj", project["name"])
        if project_id in seen:
            p.found.setdefault(f"{at}-name", "This project is listed twice.")
        seen.add(project_id)
        bullets = _bullets(project["points"], project_id)
        bank["projects"].append(
            {"id": project_id, "name": project["name"], "url": url or None, "bullets": bullets}
        )
    names = {skill.casefold(): skill for skill in reversed(draft["skills"])}
    bank["skills"] = [{"id": _id("s", key), "name": names[key]} for key in reversed(names)]
    education: list[dict[str, Any]] = []
    for n, row in _filled(draft["education"]):
        at = f"education-{n}"
        p.need(row["degree"], f"{at}-degree", "Add the degree.")
        p.need(row["school"], f"{at}-school", "Add the school.")
        p.months(at, row, today, needed=False)
        education.append({k: v for k, v in row.items() if v})
    if p.found:
        raise NotReady(p.found)
    try:
        resume = ResumeDetails.model_validate(
            {k: draft[k] for k in ("email", "phone", "location") if draft[k]}
            | {
                "links": links,
                "education": education,
                "certifications": [{"name": name} for name in draft["certifications"]],
                "pages": 1 if years[1] <= 3 else 2,
            }
        )
        checked = ExperienceBank.model_validate(bank)
    except ValidationError as exc:  # the rules above are meant to find everything first
        raise NotReady({"form": "Something here cannot be used. Check the dates."}) from exc
    text = _base_resume(draft, resume, checked)
    return Checked(draft["name"], roles, (years[0], years[1]), resume, checked, text)


def _base_resume(draft: Draft, resume: ResumeDetails, bank: ExperienceBank) -> str:
    """The confirmed details as a resume, without contact details: a model reads this."""

    def headed(title: str, lines: list[str]) -> list[str]:
        return ["", title, *lines] if lines else []

    jobs: list[str] = []
    for role in bank.roles:
        jobs.append(f"{role.title}, {role.company} | {period(role.start, role.end)}")
        jobs += [f"- {b.text}" for b in role.bullets]
    projects: list[str] = []
    for project in bank.projects:
        projects += [project.name, *(f"- {b.text}" for b in project.bullets)]
    education = [
        " | ".join(filter(None, (f"{e.degree}, {e.school}", period(e.start, e.end), e.note)))
        for e in resume.education
    ]
    return "\n".join(
        [
            draft["name"],
            *headed("Summary", [draft["summary"]] if draft["summary"] else []),
            *headed("Skills", [", ".join(s.name for s in bank.skills)]),
            *headed("Experience", jobs),
            *headed("Projects", projects),
            *headed("Education", education),
            *headed("Certifications", [c.name for c in resume.certifications]),
        ]
    )


# --- storage ----------------------------------------------------------------------------


def draft_of(saved: Onboarding, today: date) -> Draft:
    """What the person saved last, or a first draft from their resume."""
    return saved.draft or read_details(saved.resume_text or "", today)


def save_draft(engine: Engine, user_id: int, draft: Draft, now: datetime) -> None:
    with Session(engine) as s:
        s.execute(
            update(Onboarding)
            .where(Onboarding.user_id == user_id)
            .values(draft=draft, updated_at=now)
        )
        s.commit()


def confirm(engine: Engine, user_id: int, draft: Draft, now: datetime) -> str:
    """Make the person's profile from the details, or bring it up to date. Returns its name."""
    checked = check(draft, now.date())
    with Session(engine) as s:
        # The lock makes a second click wait, so it finds the profile of the first
        saved = s.scalars(
            select(Onboarding).where(Onboarding.user_id == user_id).with_for_update()
        ).one()
        user = s.scalars(select(User.name).where(User.id == user_id)).one()
        profile = s.scalars(
            select(Profile).where(Profile.user_id == user_id, Profile.source_file == WEB)
        ).one_or_none()
        spec = ProfileSpec.model_validate(
            {
                "id": profile.slug if profile else _slug(user),
                "name": checked.name,
                "target_roles": checked.target_roles,
                "experience_band": {"min_years": checked.years[0], "max_years": checked.years[1]},
                "locations": saved.locations,
                "weights": WEIGHTS,
                "visa_sponsorship_needed": draft.get("sponsorship", False),
            }
        )
        values = {
            "name": spec.name,
            "target_roles": spec.target_roles,
            "experience_min": spec.experience_band.min_years,
            "experience_max": spec.experience_band.max_years,
            "locations": [place.model_dump() for place in spec.locations],
            "visa_sponsorship_needed": spec.visa_sponsorship_needed,
            "resume": checked.resume.model_dump(exclude_none=True),
            "synced_at": now,
        }
        content = [spec.model_dump(), checked.resume.model_dump(), checked.bank.model_dump()]
        values["content_sha256"] = hashlib.sha256(
            json.dumps(content, sort_keys=True).encode()
        ).hexdigest()
        if profile is None:
            slug, profile_id = _insert(s, user_id, spec, values)
        else:
            slug, profile_id = profile.slug, profile.id
            s.execute(update(Profile).where(Profile.id == profile_id).values(**values))
        sync_bank(s, profile_id, checked.bank)
        base = {
            "text": checked.text,
            "source_file": WEB,
            "content_sha256": hashlib.sha256(checked.text.encode()).hexdigest(),
            "synced_at": now,
        }
        for role in ROLES:
            s.execute(
                insert(BaseResume)
                .values(profile_id=profile_id, role=role, **base)
                .on_conflict_do_update(constraint="uq_base_resume_profile_id_role", set_=base)
            )
        s.execute(
            update(Onboarding)
            .where(Onboarding.user_id == user_id)
            .values(draft=draft, updated_at=now)
        )
        s.commit()
    return slug


def _slug(user: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", user.lower()).strip("-")[:50] or "me"


def _insert(s: Session, user_id: int, spec: ProfileSpec, values: dict[str, Any]) -> tuple[str, int]:
    """Under the user's name, or with their number when a profile file has that name."""
    for slug in (spec.id, f"{spec.id}-{user_id}"):
        profile_id = s.scalar(
            insert(Profile)
            .values(
                slug=slug,
                user_id=user_id,
                source_file=WEB,
                hard_filters=[],
                weights=spec.weights.model_dump(),
                **values,
            )
            .on_conflict_do_nothing(index_elements=[Profile.slug])
            .returning(Profile.id)
        )
        if profile_id is not None:
            return slug, profile_id
    raise NotReady({"form": "A profile with your user name exists already."})
