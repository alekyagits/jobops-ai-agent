"""The details a person checked on the web, and the profile made from them (JOB-126).

The check page starts with a draft (``jobops.resume_reading``). The draft is kept between
visits, and only ``confirm`` turns it into a profile: the same ``ProfileSpec``, bank and
resume details that a profile file holds, checked by the same rules. So scoring and tailoring
do not know where a profile came from.

The base resume that tailoring starts from is written from the confirmed details, not taken
from the upload: what the person removed must not come back in an application.

A profile that came from a file can be changed here too (JOB-129): the page starts with what the
profile holds. Confirming moves its home to the web, and ``make profiles`` then leaves the details
alone. What the page does not show, such as an entry's id or the issuer of a certificate, stays
with the entry it belongs to.

A new resume for a profile that is there already adds to it (JOB-145). What the file does not
mention stays, because confirming makes the bank equal to the page: a project that is missing on
the page would be deleted.

Everything goes through the engine of one person.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from difflib import SequenceMatcher
from typing import Any, cast

from pydantic import ValidationError
from sqlalchemy import Engine, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops import onboarding
from jobops.alike import numbers
from jobops.db.models import BaseResume, ExperienceEntry, Onboarding, Profile, User
from jobops.postings.area import own_regions
from jobops.postings.skills import canonical_skill, extract_skills
from jobops.profiles import (
    WEB,
    Bullet,
    Education,
    ExperienceBank,
    ProfileSpec,
    Project,
    ResumeDetails,
    Role,
    Skill,
    editable,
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
    "points": 60,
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
                "pages": _pages(years[1]),
            }
        )
        checked = ExperienceBank.model_validate(bank)
    except ValidationError as exc:  # the rules above are meant to find everything first
        raise NotReady({"form": "Something here cannot be used. Check the dates."}) from exc
    text = _base_resume(draft, resume, checked)
    return Checked(draft["name"], roles, (years[0], years[1]), resume, checked, text)


def _pages(years_to: float) -> int:
    return 1 if years_to <= 3 else 2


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


# --- a profile that is there already ----------------------------------------------------


def _key(*content: str | None) -> tuple[str, ...]:
    return tuple(" ".join((c or "").casefold().split()) for c in content)


def _number(value: float) -> str:
    return f"{float(value):g}"


def from_profile(profile: Profile, entries: Iterable[ExperienceEntry]) -> Draft:
    """The fields of the page as the profile has them now."""
    rows = sorted(entries, key=lambda e: e.id)

    def points(parent: str) -> list[str]:
        return [e.text for e in rows if e.kind == "bullet" and e.parent_entry_id == parent]

    def end(value: str | None) -> str:
        return "" if value in (None, "present") else str(value)

    resume = ResumeDetails.model_validate(profile.resume)
    known = families()
    draft = from_form({})
    return draft | {
        "name": profile.name,
        "email": resume.email or "",
        "phone": resume.phone or "",
        "location": resume.location or "",
        "links": list(resume.links),
        "roles": [r for r in known if r in profile.target_roles],
        "other_roles": [r for r in profile.target_roles if r not in known],
        "sponsorship": profile.visa_sponsorship_needed,
        "years_from": _number(profile.experience_min),
        "years_to": _number(profile.experience_max),
        "skills": [e.text for e in rows if e.kind == "skill"],
        "jobs": [
            {
                "title": e.text,
                "company": e.details.get("company") or "",
                "start": e.details.get("start") or "",
                "end": end(e.details.get("end")),
                "said": "",
                "points": points(e.entry_id),
            }
            for e in rows
            if e.kind == "role"
        ],
        "projects": [
            {"name": e.text, "url": e.details.get("url") or "", "points": points(e.entry_id)}
            for e in rows
            if e.kind == "project"
        ],
        "education": [
            {
                "degree": e.degree,
                "school": e.school,
                "start": e.start or "",
                "end": end(e.end),
                "note": e.note or "",
            }
            for e in resume.education
        ],
        "certifications": [c.name for c in resume.certifications],
    }


def _kept(new: Checked, profile: Profile, entries: Iterable[ExperienceEntry]) -> Checked:
    """The checked details, with what the profile knows about them and the page does not show.
    An id stays only with the same content, so it never comes to mean something else."""
    rows = list(entries)
    parents = {
        (
            e.kind,
            *_key(e.text, *map(e.details.get, ("company", "start") if e.kind == "role" else ())),
        ): e
        for e in rows
        if e.kind in ("role", "project")
    }
    skills = {_key(e.text): e for e in rows if e.kind == "skill"}
    bullets = {(e.parent_entry_id, _key(e.text)): e for e in rows if e.kind == "bullet"}
    anywhere = {text: e for (_, text), e in bullets.items()}

    def points(found: list[Bullet], parent: ExperienceEntry | None) -> list[Bullet]:
        kept: list[Bullet] = []
        for b in found:
            same = bullets.get((parent.entry_id, _key(b.text))) if parent else None
            # Under a corrected job title a point is a new entry, about the same work
            old = same or anywhere.get(_key(b.text))
            if old is not None and old.entry_id != b.id:
                more = {"metric": old.metric, "skills": old.skills or b.skills}
                b = b.model_copy(update=more | ({"id": same.entry_id} if same else {}))
            kept.append(b)
        return kept

    roles: list[Role] = []
    for role in new.bank.roles:
        old = parents.get(("role", *_key(role.title, role.company, role.start)))
        more: dict[str, Any] = {"bullets": points(role.bullets, old)}
        if old is not None:
            more["id"] = old.entry_id
            if role.end == "present" and not old.details.get("end"):
                more["end"] = None  # the profile did not say, and the page cannot show that
        roles.append(role.model_copy(update=more))
    projects: list[Project] = []
    for project in new.bank.projects:
        old = parents.get(("project", *_key(project.name)))
        more = {"bullets": points(project.bullets, old)} | ({"id": old.entry_id} if old else {})
        projects.append(project.model_copy(update=more))
    names: list[Skill] = []
    for skill in new.bank.skills:
        old = skills.get(_key(skill.name))
        more = {"id": old.entry_id, "level": old.details.get("level", skill.level)} if old else {}
        names.append(skill.model_copy(update=more))

    before = ResumeDetails.model_validate(profile.resume)
    schools = {_key(e.degree, e.school): e for e in before.education}
    certificates = {_key(c.name): c for c in before.certifications}
    education: list[Education] = []
    for row in new.resume.education:
        was = schools.get(_key(row.degree, row.school))
        still = row.end is None and was is not None and was.end == "present"
        education.append(row.model_copy(update={"end": "present"} if still else {}))
    resume: dict[str, Any] = {
        "education": education,
        "certifications": [certificates.get(_key(c.name), c) for c in new.resume.certifications],
    }
    # A length that was chosen stays until the years ask for another one
    if _pages(float(profile.experience_max)) == _pages(new.years[1]):
        resume["pages"] = before.pages
    order = {role: n for n, role in enumerate(profile.target_roles)}
    return replace(
        new,
        target_roles=sorted(new.target_roles, key=lambda role: order.get(role, len(order))),
        resume=new.resume.model_copy(update=resume),
        bank=ExperienceBank(roles=roles, projects=projects, skills=names),
    )


# --- a new resume for a profile that is there already -----------------------------------

#: What a person looks for. A resume does not say it, so a new one does not change it.
WANTED = ("name", "roles", "other_roles", "sponsorship", "years_from", "years_to")
#: From here on two points are the same one, written slightly differently. The person chooses
#: between those that only look alike (``jobops.alike``).
ALIKE = 0.9


def _plain(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.casefold())


def _more(new: list[str], old: Iterable[str]) -> list[str]:
    """The old lines that no new line says."""
    said = [(_plain(x), numbers(x)) for x in new]

    def is_said(line: str) -> bool:
        match = SequenceMatcher(None, "", _plain(line), autojunk=False)
        for other, figures in said:
            if figures != numbers(line):  # "14 to 6 minutes" is not "14 to 8 minutes"
                continue
            match.set_seq1(other)
            if match.real_quick_ratio() >= ALIKE and match.ratio() >= ALIKE:
                return True
        return False

    return [x for x in old if not is_said(x)]


def _same_job(new: Draft, old: Draft) -> bool:
    a, b = _plain(new["company"]), _plain(old["company"])
    if not a or not b or (a not in b and b not in a):
        return False
    return new["start"] in ("", old["start"]) or _plain(new["title"]) == _plain(old["title"])


def _same(new: str, old: str) -> bool:
    a, b = _plain(new), _plain(old)
    return bool(a and b) and (a in b or b in a)


def _same_paper(new: str, old: str) -> bool:
    """``Terraform Associate, HashiCorp`` is also ``HashiCorp Terraform Associate``."""
    a, b = (set(re.findall(r"\w+", x.casefold())) for x in (new, old))
    return _same(new, old) or (bool(a) and a == b)


def with_profile(new: Draft, old: Draft) -> tuple[Draft, list[str]]:
    """The details of a new resume, together with what only the profile has; and what that is,
    in words for the person."""
    draft = copy.deepcopy(new) | {k: copy.deepcopy(old[k]) for k in WANTED}
    for name in ("email", "phone", "location", "summary"):
        draft[name] = new[name] or old[name]
    kept: dict[str, int] = {}

    def keep(what: str, count: int) -> None:
        kept[what] = kept.get(what, 0) + count

    names = {_plain(canonical_skill(x) or x) for x in new["skills"]}
    skills = [x for x in old["skills"] if _plain(canonical_skill(x) or x) not in names]
    addresses = {re.sub(r"^https?://(www\.)?|/$", "", x.casefold()) for x in new["links"]}
    links = [
        x
        for x in old["links"]
        if re.sub(r"^https?://(www\.)?|/$", "", x.casefold()) not in addresses
    ]
    papers = [
        x
        for x in old["certifications"]
        if not any(_same_paper(y, x) for y in new["certifications"])
    ]
    for name, what, rows in (
        ("skills", "skill", skills),
        ("links", "link", links),
        ("certifications", "certificate", papers),
    ):
        draft[name] = (new[name] + rows)[: MOST[name]]
        keep(what, len(draft[name]) - len(new[name]))

    for block, what in (("jobs", "job"), ("projects", "project")):
        left = list(draft[block])
        for was in old[block]:
            for row in left:
                if _same_job(row, was) if block == "jobs" else _same(row["name"], was["name"]):
                    break
            else:
                draft[block].append(copy.deepcopy(was))
                keep(what, 1)
                continue
            left.remove(row)
            points = _more(row["points"], was["points"])
            points = points[: max(0, MOST["points"] - len(row["points"]))]
            row["points"] = row["points"] + points
            keep("point of your work", len(points))
            # As the person confirmed it, unless the file says something else
            for key in ("company", "start", "title", "name", "url"):
                if key in was and (key in ("company", "name") or not row[key]):
                    row[key] = was[key]
        draft[block] = draft[block][: MOST[block]]

    schools = [
        x
        for x in old["education"]
        if not any(_same(y["school"], x["school"]) for y in new["education"])
    ]
    keep("school", len(schools))
    known = [
        next(
            (
                x
                for x in old["education"]
                if _same(y["school"], x["school"]) and _same(y["degree"], x["degree"])
            ),
            y,
        )
        for y in new["education"]
    ]
    draft["education"] = copy.deepcopy(known + schools)[: MOST["education"]]
    return draft, [_count(n, what) for what, n in kept.items() if n]


def _count(n: int, what: str) -> str:
    first, _, rest = what.partition(" ")
    return f"{n} {first}{'s' if n != 1 else ''}{' ' + rest if rest else ''}"


# --- storage ----------------------------------------------------------------------------


def _entries(s: Session, profile: Profile) -> list[ExperienceEntry]:
    return list(s.scalars(select(ExperienceEntry).where(ExperienceEntry.profile_id == profile.id)))


def _own(s: Session, user_id: int) -> Profile | None:
    return editable(s.scalars(select(Profile).where(Profile.user_id == user_id)))


def begun(engine: Engine, user_id: int) -> Onboarding | None:
    """This person's answers so far. For a profile from a file they start with what it holds;
    nothing is stored yet then."""
    saved = onboarding.find(engine)
    if saved is not None and (saved.draft is not None or saved.resume_text):
        return saved
    with Session(engine) as s:
        profile = _own(s, user_id)
        if profile is None or profile.source_file == WEB:
            return saved
        on = {choice.region.name for choice in onboarding.choices()}
        region = next((r for r in own_regions(profile.locations) if r in on), None)
        if saved is None and region is None:
            return None
        return Onboarding(
            user_id=user_id,
            region=saved.region if saved else region,
            locations=saved.locations if saved else profile.locations,
            draft=from_profile(profile, _entries(s, profile)),
        )


def draft_of(engine: Engine, saved: Onboarding, today: date) -> tuple[Draft, list[str]]:
    """What the person saved last, or a first draft from their resume; and what that draft
    kept of their profile."""
    if saved.draft:
        return saved.draft, []
    new = read_details(saved.resume_text or "", today)
    with Session(engine) as s:
        profile = _own(s, saved.user_id)
        if profile is None:
            return new, []
        return with_profile(new, from_profile(profile, _entries(s, profile)))


def waiting(engine: Engine, saved: Onboarding) -> bool:
    """Whether something changed here since the person confirmed their profile."""
    with Session(engine) as s:
        profile = _own(s, saved.user_id)
        changed = cast("datetime | None", saved.updated_at)  # none when nothing is stored yet
        return profile is not None and changed is not None and changed > profile.synced_at


def save_draft(engine: Engine, saved: Onboarding, draft: Draft, now: datetime) -> None:
    """Keep the draft, beside the places of ``saved`` when nothing was stored before."""
    values = {"draft": draft, "updated_at": now}
    with Session(engine) as s:
        s.execute(
            insert(Onboarding)
            .values(user_id=saved.user_id, region=saved.region, locations=saved.locations, **values)
            .on_conflict_do_update(index_elements=[Onboarding.user_id], set_=values)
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
        profile = _own(s, user_id)
        if profile is not None:
            checked = _kept(checked, profile, _entries(s, profile))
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
            "source_file": WEB,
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
        sources = {
            role: source
            for role, source in s.execute(
                select(BaseResume.role, BaseResume.source_file).where(
                    BaseResume.profile_id == profile_id
                )
            )
        }
        # Their own resumes for the roles stay, and one written here does not join them
        own = any(source != WEB for source in sources.values())
        for role in [r for r in ROLES if not own or sources.get(r) == WEB]:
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
