"""The PDF of a role-tailored resume (JOB-71), made with Typst like every resume (ADR 0006).

Only the ``resume`` object goes in: the match report, questions and warnings are for the
person and never reach the PDF.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass
from importlib.resources import files
from typing import Any

import typst

from jobops.resume import Contact, bare_url, page_count

MAX_PAGES = 2


@dataclass(frozen=True)
class Item:
    title: str
    place: str = ""
    dates: str = ""
    note: str = ""
    lines: tuple[str, ...] = ()


@dataclass(frozen=True)
class Section:
    title: str
    entries: tuple[Item, ...]


@dataclass(frozen=True)
class Group:
    category: str
    items: tuple[str, ...]


@dataclass(frozen=True)
class Layout:
    name: str
    contact: tuple[Contact, ...]
    summary: str
    skills: tuple[Group, ...]
    sections: tuple[Section, ...]
    achievements: tuple[str, ...]


def layout(resume: dict[str, Any]) -> Layout:
    """The template's input, from a checked ``resume`` object."""
    h = resume["header"]
    contact = [
        Contact(h["email"], f"mailto:{h['email']}") if h["email"] else None,
        Contact(h["phone"]) if h["phone"] else None,
        Contact(h["location"]) if h["location"] else None,
        *(Contact(bare_url(h[k]), h[k]) if h[k] else None for k in ("linkedin", "github")),
        Contact(bare_url(h["portfolio"]), h["portfolio"]) if h["portfolio"] else None,
        Contact(f"Notice period: {h['notice_period']}") if h["notice_period"] else None,
    ]
    jobs = tuple(
        Item(
            j["title"],
            ", ".join(p for p in (j["company"], j["location"]) if p),
            _dates(j["start_date"], j["end_date"]),
            lines=tuple(j["bullets"]),
        )
        for j in resume["experience"]
    )
    projects = tuple(
        Item(
            p["name"],
            bare_url(p["link"]) if p["link"] else "",
            note=", ".join(p["tech"]),
            lines=tuple(p["bullets"]),
        )
        for p in resume["projects"]
    )
    education = tuple(
        Item(
            ", ".join(x for x in (e["degree"], e["field"]) if x),
            ", ".join(x for x in (e["institution"], e["location"]) if x),
            _dates(e["start_date"], e["end_date"]),
            lines=(e["score"],) if e["score"] else (),
        )
        for e in resume["education"]
    )
    certifications = tuple(
        Item(
            c["name"],
            c["issuer"],
            c["date"],
            note=f"Credential ID {c['credential_id']}" if c["credential_id"] else "",
        )
        for c in resume["certifications"]
    )
    sections = (
        Section("Experience", jobs),
        Section("Projects", projects),
        Section("Education", education),
        Section("Certifications", certifications),
    )
    return Layout(
        name=h["name"],
        contact=tuple(c for c in contact if c is not None),
        summary=resume["summary"],
        skills=tuple(
            Group(g["category"], tuple(g["items"])) for g in resume["skills"] if g["items"]
        ),
        sections=tuple(s for s in sections if s.entries),
        achievements=tuple(resume["achievements"]),
    )


def _dates(start: str, end: str) -> str:
    return " - ".join(d for d in (start, end) if d)


def render_role(resume: dict[str, Any]) -> bytes:
    """The PDF. The same resume always gives the same bytes."""
    template = files("jobops.data").joinpath("role_resume.typ").read_bytes()
    compiler = typst.Compiler(
        template,
        ignore_system_fonts=True,
        sys_inputs={"resume": json.dumps(asdict(layout(resume)))},
    )
    pdf = compiler.compile(format="pdf", timestamp=0)
    if not isinstance(pdf, bytes):
        raise RuntimeError("Typst returned no PDF")
    return pdf


__all__ = ["MAX_PAGES", "Layout", "layout", "page_count", "render_role"]
