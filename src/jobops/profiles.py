"""Profiles and the experience bank (JOB-36).

A profile file (``profiles/<id>.yaml``) holds one job seeker's targets and their
experience bank:

* ``profile``: target roles, experience band, locations with allowed work modes, hard
  filters, weights for the five score dimensions (summing to 100) and a resume path;
* ``experience_bank``: roles and projects with their bullets, and skills. Every entry has
  a stable ``id``; tailored resume lines must cite one (R9), so ids never get reused;
* ``resume`` (optional): contact details and education. Only resume PDFs use them, and they
  are never sent to a model.

``load_profile`` validates a file and reports every problem with its place in the file.
``sync_profiles`` writes valid files to ``profile`` and ``experience_entry``: the file is
the source of truth, so entries removed from it are removed from the database too. Once the
person confirmed their details on the web, that is their home (``jobops.details``): the file
then only brings the base resumes.

Profile files are personal and git-ignored; only ``profiles/example.yaml`` (fake data) is
committed, and it is skipped by ``sync`` unless asked for.

    python -m jobops.profiles check            # validate every file, write nothing
    python -m jobops.profiles sync             # validate, then write to the database
"""

from __future__ import annotations

import argparse
import hashlib
import logging
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import BaseResume, ExperienceEntry, Profile
from jobops.postings.location import canonical_place, region_of_place
from jobops.regions import REGIONS
from jobops.role_tailoring.prompts import Role as TailorRole
from jobops.settings import get_settings
from jobops.users import find_user_id

log = logging.getLogger(__name__)

PROFILES_DIR = Path("profiles")
EXAMPLE = "example.yaml"
#: ``Profile.source_file`` of a profile that its person made on the web (``jobops.details``)
WEB = "web"
#: How the ids of entries start that a person told the chat (``jobops.new_facts``)
FROM_CHAT = "chat-"


def editable(profiles: Iterable[Profile]) -> Profile | None:
    """Which of one person's profiles the web pages show and change: the one kept there, or
    else the only one that came from a file. The fake ``example`` does not count."""
    rows = list(profiles)
    web = [p for p in rows if p.source_file == WEB]
    files = [p for p in rows if p.source_file not in (WEB, EXAMPLE)]
    return web[0] if web else files[0] if len(files) == 1 else None


Id = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,99}$")]
Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Mode = Literal["onsite", "hybrid", "remote"]
Month = Annotated[str, StringConstraints(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")]


def _to_month(value: object) -> object:
    """YAML reads 2025-01-15 as a date; keep just the month."""
    return value.strftime("%Y-%m") if isinstance(value, date) else value


YearMonth = Annotated[Month, BeforeValidator(_to_month)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Location(_Strict):
    """A place the person would work, and how: a city, a US state, or a country, which means
    anywhere in it."""

    city: Text
    work_modes: list[Mode] = Field(min_length=1)

    @field_validator("city")
    @classmethod
    def _canonical(cls, value: str) -> str:
        """Same spelling as postings use: "Bangalore" becomes "Bengaluru"."""
        return canonical_place(value)

    @field_validator("work_modes")
    @classmethod
    def _unique_modes(cls, value: list[Mode]) -> list[Mode]:
        return list(dict.fromkeys(value))


class ExperienceBand(_Strict):
    min_years: float = Field(ge=0, le=50)
    max_years: float = Field(ge=0, le=50)

    @model_validator(mode="after")
    def _ordered(self) -> ExperienceBand:
        if self.min_years > self.max_years:
            raise ValueError("min_years is larger than max_years")
        return self


class Weights(_Strict):
    """Points per score dimension (R4). They must add up to 100."""

    role_fit: int = Field(ge=0, le=100)
    skills: int = Field(ge=0, le=100)
    experience: int = Field(ge=0, le=100)
    location: int = Field(ge=0, le=100)
    freshness: int = Field(ge=0, le=100)

    @model_validator(mode="after")
    def _sum_to_100(self) -> Weights:
        total = sum(self.model_dump().values())
        if total != 100:
            raise ValueError(f"weights add up to {total}, not 100")
        return self


class ProfileSpec(_Strict):
    id: Id
    name: Text
    target_roles: list[Text] = Field(min_length=1)
    experience_band: ExperienceBand
    locations: list[Location] = Field(min_length=1)
    hard_filters: list[Text] = []
    visa_sponsorship_needed: bool = False
    weights: Weights
    resume_path: str | None = None

    @field_validator("target_roles")
    @classmethod
    def _unique_roles(cls, value: list[str]) -> list[str]:
        return _no_duplicates(value, "target role")


class Bullet(_Strict):
    id: Id
    text: Text
    skills: list[Text] = []
    metric: Text | None = None


class Role(_Strict):
    id: Id
    title: Text
    company: Text
    start: YearMonth
    end: YearMonth | Literal["present"] | None = None
    bullets: list[Bullet] = []

    @model_validator(mode="after")
    def _ordered(self) -> Role:
        if self.end not in (None, "present") and self.end < self.start:
            raise ValueError(f"role {self.id} ends ({self.end}) before it starts ({self.start})")
        return self


class Project(_Strict):
    id: Id
    name: Text
    url: str | None = None
    bullets: list[Bullet] = []


class Skill(_Strict):
    id: Id
    name: Text
    level: Literal["strong", "working", "familiar"] = "working"


class ExperienceBank(_Strict):
    roles: list[Role] = []
    projects: list[Project] = []
    skills: list[Skill] = []

    @model_validator(mode="after")
    def _ids_unique(self) -> ExperienceBank:
        ids = [r.id for r in self.roles] + [p.id for p in self.projects]
        ids += [s.id for s in self.skills]
        ids += [b.id for r in self.roles for b in r.bullets]
        ids += [b.id for p in self.projects for b in p.bullets]
        _no_duplicates(ids, "experience-bank id")
        names = [s.name.lower() for s in self.skills]
        _no_duplicates(names, "skill name")
        return self


class Education(_Strict):
    degree: Text
    school: Text
    start: YearMonth | None = None
    end: YearMonth | Literal["present"] | None = None
    note: Text | None = None  # such as a grade

    @model_validator(mode="after")
    def _ordered(self) -> Education:
        if self.start and self.end not in (None, "present") and self.end < self.start:
            raise ValueError(f"{self.degree} ends ({self.end}) before it starts ({self.start})")
        return self


class Certification(_Strict):
    name: Text
    issuer: Text | None = None
    date: YearMonth | None = None
    credential_id: Text | None = None


class ResumeDetails(_Strict):
    """What a resume needs besides the bank."""

    email: Annotated[str, StringConstraints(pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")] | None = None
    phone: Text | None = None
    location: Text | None = None
    links: list[Annotated[str, StringConstraints(pattern=r"^https?://\S+$")]] = []
    education: list[Education] = []
    certifications: list[Certification] = []
    #: How many full pages a role-tailored resume should have (JOB-74).
    pages: Literal[1, 2] = 2


class ProfileFile(_Strict):
    profile: ProfileSpec
    resume: ResumeDetails = ResumeDetails()
    #: Role to the base resume (.docx) for it, relative to the profile file (JOB-71).
    base_resumes: dict[TailorRole, str] = {}
    experience_bank: ExperienceBank


def base_resume_files(path: Path, pf: ProfileFile) -> dict[TailorRole, Path]:
    """Each role's base resume, as a path from the working directory."""
    return {role: path.parent / name for role, name in pf.base_resumes.items()}


def _no_duplicates(values: list[str], what: str) -> list[str]:
    dupes = sorted(v for v, n in Counter(values).items() if n > 1)
    if dupes:
        raise ValueError(f"duplicate {what}: {', '.join(dupes)}")
    return values


class ProfileError(ValueError):
    """A profile file that cannot be used, with every problem found in it."""

    def __init__(self, path: Path, problems: list[str]) -> None:
        self.path = path
        self.problems = problems
        super().__init__(f"{path}: " + "; ".join(problems))


def _countries(names: set[str]) -> str:
    return ", ".join(region.country for region in REGIONS.values() if region.name in names)


def load_profile(path: Path) -> ProfileFile:
    """Read and validate one profile file. Raises ``ProfileError`` listing each problem."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ProfileError(path, [f"cannot read: {exc}"]) from exc
    try:
        loaded = ProfileFile.model_validate(data)
    except ValidationError as exc:
        problems = [
            f"{'.'.join(str(p) for p in err['loc']) or '(file)'}: {err['msg']}"
            for err in exc.errors()
        ]
        raise ProfileError(path, problems) from exc
    if loaded.profile.id != path.stem and path.name != EXAMPLE:
        raise ProfileError(
            path, [f"profile.id is {loaded.profile.id!r}; name the file {loaded.profile.id}.yaml"]
        )
    on = {region.name for region in get_settings().regions}
    off = [
        f"profile.locations.{i}: {place.city} is in the region {region!r}, which is switched off; "
        f"add it to JOBOPS_REGIONS or remove the place (countries: {_countries(on)})"
        for i, place in enumerate(loaded.profile.locations)
        if (region := region_of_place(place.city)) not in on
    ]
    if off:
        raise ProfileError(path, off)
    missing = [
        f"base_resumes.{role}: {file} is not a .docx file"
        if file.suffix.lower() != ".docx"
        else f"base_resumes.{role}: {file} not found"
        for role, file in base_resume_files(path, loaded).items()
        if file.suffix.lower() != ".docx" or not file.is_file()
    ]
    if missing:
        raise ProfileError(path, missing)
    return loaded


def profile_files(directory: Path = PROFILES_DIR, include_example: bool = False) -> list[Path]:
    files = sorted(directory.glob("*.yaml")) + sorted(directory.glob("*.yml"))
    return [f for f in files if include_example or f.name != EXAMPLE]


@dataclass
class SyncReport:
    profiles: list[str] = field(default_factory=list[str])
    added: int = 0
    updated: int = 0
    removed: int = 0
    base_resumes: int = 0
    unchanged_profiles: list[str] = field(default_factory=list[str])
    on_web: list[str] = field(default_factory=list[str])  # only their base resumes were read


def entries(bank: ExperienceBank) -> list[dict[str, Any]]:
    """The bank flattened into ``experience_entry`` rows (without ``profile_id``)."""
    rows: list[dict[str, Any]] = []

    def add(entry_id: str, kind: str, text: str, parent: str | None = None, **extra: Any) -> None:
        skills = extra.pop("skills", [])
        metric = extra.pop("metric", None)
        rows.append(
            {
                "entry_id": entry_id,
                "kind": kind,
                "parent_entry_id": parent,
                "text": text,
                "skills": list(skills),
                "metric": metric,
                "details": {k: v for k, v in extra.items() if v is not None},
            }
        )

    for role in bank.roles:
        add(role.id, "role", role.title, company=role.company, start=role.start, end=role.end)
        for b in role.bullets:
            add(b.id, "bullet", b.text, role.id, skills=b.skills, metric=b.metric)
    for project in bank.projects:
        add(project.id, "project", project.name, url=project.url)
        for b in project.bullets:
            add(b.id, "bullet", b.text, project.id, skills=b.skills, metric=b.metric)
    for skill in bank.skills:
        add(skill.id, "skill", skill.name, level=skill.level)
    return rows


def sync_profiles(engine: Engine, paths: list[Path], user: str | None = None) -> SyncReport:
    """Validate every file first, then write them all in one transaction, as profiles of
    ``user`` (default: ``JOBOPS_USER``)."""
    loaded = [(path, load_profile(path)) for path in paths]  # raises before any write
    report = SyncReport()
    with Session(engine) as s:
        user_id = find_user_id(s, user or get_settings().jobops_user)
        for path, pf in loaded:
            _sync_one(s, path, pf, user_id, report)
        s.commit()
    return report


def _sync_one(s: Session, path: Path, pf: ProfileFile, user_id: int, report: SyncReport) -> None:
    spec = pf.profile
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    values = {
        "slug": spec.id,
        "user_id": user_id,
        "name": spec.name,
        "target_roles": spec.target_roles,
        "experience_min": spec.experience_band.min_years,
        "experience_max": spec.experience_band.max_years,
        "locations": [loc.model_dump() for loc in spec.locations],
        "hard_filters": spec.hard_filters,
        "visa_sponsorship_needed": spec.visa_sponsorship_needed,
        "weights": spec.weights.model_dump(),
        "resume_path": spec.resume_path,
        "resume": pf.resume.model_dump(exclude_none=True),
        "source_file": path.name,
        "content_sha256": digest,
    }
    old = s.scalars(select(Profile).where(Profile.slug == spec.id)).one_or_none()
    if old is not None and old.user_id != user_id:
        raise ProfileError(path, [f"profile.id: {spec.id!r} is taken; choose another"])
    if old is not None and old.source_file == WEB:
        if not pf.base_resumes:
            raise ProfileError(
                path,
                [f"profile.id: {spec.id!r} is kept on the web; choose another, or edit it there"],
            )
        report.profiles.append(spec.id)
        report.on_web.append(spec.id)
        _sync_base_resumes(s, path, pf, old.id, report)
        return
    current = old.content_sha256 if old else None
    stmt = insert(Profile).values(values)
    profile_id = s.execute(
        stmt.on_conflict_do_update(
            index_elements=[Profile.slug], set_={**values, "synced_at": func.now()}
        ).returning(Profile.id)
    ).scalar_one()
    report.profiles.append(spec.id)
    if current == digest:
        report.unchanged_profiles.append(spec.id)

    _sync_base_resumes(s, path, pf, profile_id, report)
    added, updated, removed = sync_bank(s, profile_id, pf.experience_bank, keep_chat=True)
    report.added += added
    report.updated += updated
    report.removed += removed


def sync_bank(
    s: Session, profile_id: int, bank: ExperienceBank, keep_chat: bool = False
) -> tuple[int, int, int]:
    """Make the stored bank equal to this one; returns how many were added, updated, removed.
    ``keep_chat`` leaves what the person told the chat: a file does not know about it."""
    added = updated = 0
    wanted = {row["entry_id"]: row for row in entries(bank)}
    existing = {
        e.entry_id: e
        for e in s.scalars(select(ExperienceEntry).where(ExperienceEntry.profile_id == profile_id))
    }
    texts = {row["text"].casefold() for row in wanted.values()}

    def stays(e: ExperienceEntry) -> bool:
        return (
            keep_chat
            and e.entry_id.startswith(FROM_CHAT)
            and (e.parent_entry_id is None or e.parent_entry_id in wanted)
            and e.text.casefold() not in texts  # the file has it by now
        )

    gone = [i for i, e in existing.items() if i not in wanted and not stays(e)]
    if gone:
        s.execute(
            delete(ExperienceEntry).where(
                ExperienceEntry.profile_id == profile_id, ExperienceEntry.entry_id.in_(gone)
            )
        )
    for entry_id, row in wanted.items():
        entry = existing.get(entry_id)
        if entry is None:
            s.add(ExperienceEntry(profile_id=profile_id, **row))
            added += 1
        elif any(getattr(entry, k) != v for k, v in row.items()):
            for k, v in row.items():
                setattr(entry, k, v)
            updated += 1
    return added, updated, len(gone)


def _sync_base_resumes(
    s: Session, path: Path, pf: ProfileFile, profile_id: int, report: SyncReport
) -> None:
    """Read each base resume's text here, where the file is, and store it for the app."""
    from jobops.role_tailoring.inputs import docx_text  # local: python-docx is slow to import

    files = base_resume_files(path, pf)
    s.execute(
        delete(BaseResume).where(
            BaseResume.profile_id == profile_id,
            BaseResume.role.not_in(list(files)),
            BaseResume.source_file != WEB,  # written from the details on the web
        )
    )
    for role, file in files.items():
        data = file.read_bytes()
        try:
            text = docx_text(data)
        except Exception as exc:  # python-docx raises several types for a broken file
            raise ProfileError(path, [f"base_resumes.{role}: cannot read {file}: {exc}"]) from exc
        if not text.strip():
            raise ProfileError(path, [f"base_resumes.{role}: {file} has no text"])
        values = {
            "text": text,
            "source_file": file.name,
            "content_sha256": hashlib.sha256(data).hexdigest(),
        }
        s.execute(
            insert(BaseResume)
            .values(profile_id=profile_id, role=role, **values)
            .on_conflict_do_update(
                constraint="uq_base_resume_profile_id_role",
                set_={**values, "synced_at": func.now()},
            )
        )
        report.base_resumes += 1


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m jobops.profiles", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    for cmd in ("check", "sync"):
        sp = sub.add_parser(cmd)
        sp.add_argument("files", nargs="*", type=Path, help="default: every file in profiles/")
        sp.add_argument("--dir", type=Path, default=PROFILES_DIR)
        sp.add_argument(
            "--include-example", action="store_true", help=f"also use {EXAMPLE} (fake data)"
        )
    a = p.parse_args(argv)
    paths = a.files or profile_files(a.dir, include_example=a.include_example or a.cmd == "check")
    if not paths:
        raise SystemExit(f"no profile files in {a.dir}/ (copy {EXAMPLE} to <you>.yaml)")

    if a.cmd == "check":
        bad = 0
        for path in paths:
            try:
                pf = load_profile(path)
            except ProfileError as exc:
                bad += 1
                print(f"{path}: INVALID")
                for problem in exc.problems:
                    print(f"  - {problem}")
                continue
            n = len(entries(pf.experience_bank))
            roles = ", ".join(str(r) for r in pf.base_resumes) or "none"
            print(f"{path}: ok ({pf.profile.id}, {n} bank entries, base resumes: {roles})")
        if bad:
            raise SystemExit(1)
        return

    from jobops.db import make_engine

    engine = make_engine()
    try:
        report = sync_profiles(engine, paths)
        print(
            f"synced {', '.join(report.profiles)}: {report.added} entries added, "
            f"{report.updated} updated, {report.removed} removed; "
            f"{report.base_resumes} base resumes read"
        )
        for slug in report.on_web:
            print(f"{slug}: details kept as confirmed under My details; only base resumes read")
        from jobops.scoring.prescore import score_stale  # local: scoring imports this

        scored = score_stale(engine, report.profiles)
        print(f"pre-scored {scored.scored} postings ({scored.unchanged} unchanged)")
    except ProfileError as exc:
        raise SystemExit(
            "\n  - ".join([f"{exc.path}: INVALID, nothing written", *exc.problems])
        ) from exc
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
