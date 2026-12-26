"""Resume PDFs (R9.3, JOB-52): one template that applicant tracking systems can read.

``build`` puts a resume together. Employers, dates, contact details and education come from
the profile; the caller chooses the bullets, skills and summary lines. ``render`` turns it
into a PDF with Typst (docs/adr/0006-resume-pdfs-with-typst.md).

The command makes a full, untailored resume straight from a profile file, to check the
contact details and the look. It needs no database, and the PDF is git-ignored:

    python -m jobops.resume example        # resumes/example.pdf
"""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from importlib.resources import files
from pathlib import Path

import typst

from jobops.db.models import ExperienceEntry
from jobops.profiles import (
    EXAMPLE,
    PROFILES_DIR,
    ProfileError,
    ProfileFile,
    ResumeDetails,
    entries,
    load_profile,
)
from jobops.resume_style import A4, Style, style_for

OUT_DIR = Path("resumes")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass(frozen=True)
class Contact:
    text: str
    url: str = ""


@dataclass(frozen=True)
class Item:
    """A job, project or degree, with its lines."""

    title: str
    place: str = ""
    dates: str = ""
    lines: tuple[str, ...] = ()


@dataclass(frozen=True)
class Section:
    title: str
    entries: tuple[Item, ...]


@dataclass(frozen=True)
class Resume:
    """Everything on the page, in reading order."""

    name: str
    contact: tuple[Contact, ...]
    summary: tuple[str, ...]
    sections: tuple[Section, ...]
    skills: tuple[str, ...]
    education: tuple[Item, ...]
    paper: str = A4.paper


def build(
    name: str,
    details: ResumeDetails,
    bank: Sequence[ExperienceEntry],
    chosen: Mapping[str, Sequence[str]],
    skills: Sequence[str],
    summary: Sequence[str] = (),
    style: Style = A4,
) -> Resume:
    """``chosen`` maps the id of each role or project to show to its lines. Roles come out
    newest first, as readers expect; projects keep the order they were chosen in. ``style`` is
    the look the job's country expects."""
    by_id = {e.entry_id: e for e in bank}
    picked = [(by_id[key], style.lines(lines)) for key, lines in chosen.items()]
    roles = sorted(
        (p for p in picked if p[0].kind == "role"),
        key=lambda p: (p[0].details.get("end") == "present", p[0].details["start"]),
        reverse=True,
    )
    jobs = tuple(
        Item(
            e.text,
            e.details["company"],
            period(e.details.get("start"), e.details.get("end")),
            lines,
        )
        for e, lines in roles
    )
    projects = tuple(
        Item(e.text, bare_url(e.details.get("url") or ""), lines=lines)
        for e, lines in picked
        if e.kind == "project"
    )
    sections = (Section("Experience", jobs), Section("Projects", projects))
    return Resume(
        name=name,
        contact=contacts(details, style),
        summary=style.lines(summary),
        sections=tuple(s for s in sections if s.entries),
        skills=tuple(skills),
        education=tuple(
            Item(d.degree, d.school, period(d.start, d.end), (grade(d.note),) if d.note else ())
            for d in details.education
        ),
        paper=style.paper,
    )


def contacts(details: ResumeDetails, style: Style = A4) -> tuple[Contact, ...]:
    place = details.location or ""
    found = [Contact(style.location(place))] if place else []
    if details.phone:
        found.append(Contact(style.phone(details.phone, place)))
    if details.email:
        found.append(Contact(details.email, f"mailto:{details.email}"))
    return (*found, *(Contact(bare_url(url), url) for url in details.links))


def bare_url(url: str) -> str:
    """``https://www.example.com/me/`` -> ``example.com/me``."""
    return url.split("://", 1)[-1].removeprefix("www.").rstrip("/")


def grade(note: str) -> str:
    """``3.9`` -> ``GPA: 3.9``. What has words or a percent sign already says what it is."""
    bare = re.fullmatch(r"(\d{1,2}(?:\.\d+)?)(?:\s*/\s*\d{1,2}(?:\.\d+)?)?", note.strip())
    return f"GPA: {note.strip()}" if bare and float(bare[1]) <= 10 else note


def period(start: str | None, end: str | None) -> str:
    """``2025-01`` and ``2025-06`` -> ``Jan 2025 - Jun 2025``."""
    return " - ".join(month(m) for m in (start, end) if m)


def month(value: str) -> str:
    if value == "present":
        return "Present"
    year, number = value.split("-")
    return f"{MONTHS[int(number) - 1]} {year}"


def render(resume: Resume) -> bytes:
    """The PDF. The same resume always gives the same bytes, on every computer: only the
    fonts that come with Typst are used, and the creation date is fixed."""
    template = files("jobops.data").joinpath("resume.typ").read_bytes()
    compiler = typst.Compiler(
        template, ignore_system_fonts=True, sys_inputs={"resume": json.dumps(asdict(resume))}
    )
    pdf = compiler.compile(format="pdf", timestamp=0)
    if not isinstance(pdf, bytes):
        raise RuntimeError("Typst returned no PDF")
    return pdf


def page_count(pdf: bytes) -> int:
    """Pages of a PDF made by ``render``, which writes page objects uncompressed."""
    return len(re.findall(rb"/Type\s*/Page\b", pdf))


def full_resume(profile: ProfileFile) -> Resume:
    """The whole experience bank, word for word."""
    bank = [ExperienceEntry(**row) for row in entries(profile.experience_bank)]
    chosen = {
        e.entry_id: [b.text for b in bank if b.parent_entry_id == e.entry_id]
        for e in bank
        if e.kind in ("role", "project")
    }
    skills = [e.text for e in bank if e.kind == "skill"]
    style = style_for((), [place.model_dump() for place in profile.profile.locations])
    return build(profile.profile.name, profile.resume, bank, chosen, skills, style=style)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="python -m jobops.resume", description="Make a full, untailored resume PDF."
    )
    p.add_argument("profile", help="profile id, such as 'example'")
    p.add_argument("--out", type=Path, help="default: resumes/<profile>.pdf")
    a = p.parse_args(argv)
    path = PROFILES_DIR / (EXAMPLE if a.profile == "example" else f"{a.profile}.yaml")
    try:
        profile = load_profile(path)
    except ProfileError as exc:
        raise SystemExit("\n  - ".join([f"{exc.path}: INVALID", *exc.problems])) from exc
    out: Path = a.out or OUT_DIR / f"{profile.profile.id}.pdf"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(render(full_resume(profile)))
    print(f"wrote {out}")
    missing = [f for f in ("email", "phone", "education") if not getattr(profile.resume, f)]
    if missing:
        print(f"not in {path} yet, under 'resume': {', '.join(missing)}")


if __name__ == "__main__":
    main()
