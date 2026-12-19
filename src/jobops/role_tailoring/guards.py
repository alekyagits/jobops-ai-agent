"""What JobOps enforces itself instead of trusting the model (JOB-71).

* **Locked fields.** The name, contact details, employers, employment dates and education
  come from the profile and the experience bank, and so do certifications.
  Whatever the model wrote there is replaced with the original, and each replacement is
  reported (by field, never by value).
* **Facts.** Every number and skill in the resume must appear in the base resume or the
  bank. One that does not rejects the answer: the model has to drop it or say it plainly.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

from jobops.db.models import ExperienceEntry
from jobops.postings.skills import canonical_skill
from jobops.profiles import ResumeDetails
from jobops.resume import month
from jobops.tailoring import NUMBER


@dataclass(frozen=True)
class Locked:
    """The facts a model may not change."""

    name: str
    details: ResumeDetails
    bank: Sequence[ExperienceEntry]
    base_resume: str  # the text the model was given

    @property
    def roles(self) -> list[ExperienceEntry]:
        return [e for e in self.bank if e.kind == "role"]

    def sources(self) -> str:
        """Everything a resume line may draw on, as one text."""
        parts = [self.base_resume]
        for e in self.bank:
            parts += [e.text, e.metric or "", *e.skills, *(str(v) for v in e.details.values())]
        for d in self.details.education:
            parts += [d.degree, d.school, d.note or "", d.start or "", d.end or ""]
        for c in self.details.certifications:
            parts += [c.name, c.issuer or "", c.date or ""]
        return "\n".join(parts)


@dataclass
class Guarded:
    data: dict[str, Any]
    restored: list[str] = field(default_factory=list[str])  # "experience.0.company"
    problems: list[str] = field(default_factory=list[str])


def guard(data: dict[str, Any], locked: Locked) -> Guarded:
    """Put the locked facts back and check the rest; ``data`` is changed in place."""
    out = Guarded(data)
    resume: dict[str, Any] = data["resume"]
    _header(resume["header"], locked, out)
    _experience(resume["experience"], locked, out)
    _education(resume, locked, out)
    _certifications(resume, locked, out)
    out.problems += fact_problems(resume, locked)
    return out


def _set(obj: dict[str, Any], key: str, value: str, where: str, out: Guarded) -> None:
    if obj.get(key, "") != value:
        obj[key] = value
        out.restored.append(where)


def _header(header: dict[str, Any], locked: Locked, out: Guarded) -> None:
    d = locked.details
    links = list(d.links)
    linkedin = next((u for u in links if "linkedin.com" in u), "")
    github = next((u for u in links if "github.com" in u), "")
    others = [u for u in links if u not in (linkedin, github)]
    _set(header, "name", locked.name, "header.name", out)
    _set(header, "email", d.email or "", "header.email", out)
    _set(header, "phone", d.phone or "", "header.phone", out)
    _set(header, "linkedin", linkedin, "header.linkedin", out)
    _set(header, "github", github, "header.github", out)
    _set(header, "portfolio", others[0] if others else "", "header.portfolio", out)
    if d.location:
        _set(header, "location", d.location, "header.location", out)
    notice = header.get("notice_period", "")
    if notice and notice.casefold() not in locked.base_resume.casefold():
        _set(header, "notice_period", "", "header.notice_period", out)


def _key(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.casefold())


def _experience(items: list[dict[str, Any]], locked: Locked, out: Guarded) -> None:
    used: set[str] = set()
    for i, item in enumerate(items):
        role = _match_role(item, locked.roles, used)
        if role is None:
            if _key(item.get("company", "")) and _key(item["company"]) in _key(locked.base_resume):
                continue  # an employer the base resume has and the bank does not
            out.problems.append(
                f"resume.experience.{i}: {item.get('company', '')!r} is not an employer in the "
                "base resume or the experience bank"
            )
            continue
        used.add(role.entry_id)
        where = f"experience.{i}"
        _set(item, "company", role.details["company"], f"{where}.company", out)
        _set(item, "title", role.text, f"{where}.title", out)
        _set(item, "start_date", month(role.details["start"]), f"{where}.start_date", out)
        end = role.details.get("end")
        _set(item, "end_date", month(end) if end else "", f"{where}.end_date", out)


def _match_role(
    item: dict[str, Any], roles: Sequence[ExperienceEntry], used: set[str]
) -> ExperienceEntry | None:
    company = _key(item.get("company", ""))
    if not company:
        return None
    same = [
        r
        for r in roles
        if r.entry_id not in used
        and (company in _key(r.details["company"]) or _key(r.details["company"]) in company)
    ]
    for r in same:
        if _key(r.text) == _key(item.get("title", "")):
            return r
    for r in same:
        if month(r.details["start"]) == item.get("start_date"):
            return r
    return same[0] if same else None


def _education(resume: dict[str, Any], locked: Locked, out: Guarded) -> None:
    mine = locked.details.education
    if not mine:  # nothing in the profile: education comes from the base resume
        for i, item in enumerate(resume["education"]):
            school = item.get("institution", "")
            if school and _key(school) not in _key(locked.base_resume):
                out.problems.append(f"resume.education.{i}: {school!r} is not in the base resume")
        return
    given = {_key(e.get("institution", "")): e for e in resume["education"]}
    rebuilt = [
        {
            "degree": d.degree,
            "field": _field(d.degree, given.get(_key(d.school), {}).get("field", "")),
            "institution": d.school,
            "location": given.get(_key(d.school), {}).get("location", ""),
            "start_date": month(d.start) if d.start else "",
            "end_date": month(d.end) if d.end else "",
            "score": d.note or "",
        }
        for d in mine
    ]
    if rebuilt != resume["education"]:
        resume["education"] = rebuilt
        out.restored.append("education")


def _certifications(resume: dict[str, Any], locked: Locked, out: Guarded) -> None:
    mine = [
        {
            "name": c.name,
            "issuer": c.issuer or "",
            "date": month(c.date) if c.date else "",
            "credential_id": c.credential_id or "",
        }
        for c in locked.details.certifications
    ]
    if mine and mine != resume["certifications"]:  # none in the profile: see fact_problems
        resume["certifications"] = mine
        out.restored.append("certifications")


def _field(degree: str, field: str) -> str:
    """The model's field of study, unless the profile's degree already names it."""
    return "" if _key(field) and _key(field) in _key(degree) else field


# --- facts ------------------------------------------------------------------------------


def fact_problems(resume: dict[str, Any], locked: Locked) -> list[str]:
    """Numbers and skills that neither the base resume nor the bank has."""
    sources = locked.sources()
    known_numbers = numbers(sources)
    known_text = sources.casefold()
    bank_skills = {
        _skill(s) for e in locked.bank for s in ([e.text] if e.kind == "skill" else e.skills)
    }
    problems: list[str] = []
    for where, text in _lines(resume):
        extra = sorted(numbers(text) - known_numbers)
        if extra:
            problems.append(f"resume.{where}: {', '.join(extra)} is not in the base resume or bank")
    for where, skill in _skill_names(resume):
        if skill.casefold() not in known_text and _skill(skill) not in bank_skills:
            problems.append(f"resume.{where}: {skill!r} is not in the base resume or bank")
    for i, cert in enumerate(resume["certifications"]):
        name = cert.get("name", "")
        if name and name.casefold() not in known_text:
            problems.append(f"resume.certifications.{i}: {name!r} is not in the base resume")
    return problems


def numbers(text: str) -> set[str]:
    """The numbers in a text. "57%" also allows a plain 57; "1,200" equals "1200"."""
    found = {n.replace(",", "") for n in NUMBER.findall(text)}
    return found | {n.removesuffix("%") for n in found}


def _skill(name: str) -> str:
    return (canonical_skill(name) or name).casefold()


def _lines(resume: dict[str, Any]) -> Iterator[tuple[str, str]]:
    yield "summary", resume["summary"]
    for i, job in enumerate(resume["experience"]):
        for j, bullet in enumerate(job["bullets"]):
            yield f"experience.{i}.bullets.{j}", bullet
    for i, project in enumerate(resume["projects"]):
        yield f"projects.{i}.name", project["name"]
        for j, bullet in enumerate(project["bullets"]):
            yield f"projects.{i}.bullets.{j}", bullet
    for i, line in enumerate(resume["achievements"]):
        yield f"achievements.{i}", line


def _skill_names(resume: dict[str, Any]) -> Iterable[tuple[str, str]]:
    for i, group in enumerate(resume["skills"]):
        for j, item in enumerate(group["items"]):
            yield f"skills.{i}.items.{j}", item
    for i, project in enumerate(resume["projects"]):
        for j, item in enumerate(project["tech"]):
            yield f"projects.{i}.tech.{j}", item
