"""The PDF of a role-tailored resume (JOB-71), made with Typst like every resume (ADR 0006).

Only the ``resume`` object goes in: the match report, questions and warnings are for the
person and never reach the PDF.

``fit`` picks the roomiest spacing that still keeps to the wanted number of pages, so the
last page is full without any change to the words (JOB-74).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Any

import typst

from jobops.resume import Contact, bare_url, grade, page_count
from jobops.resume_style import A4, Style

#: Open Sans, for the US layout; Typst itself brings the font of the other one.
FONTS = Path(__file__).parents[1] / "data" / "fonts"
#: Spacing steps from tight to roomy; the template turns them into sizes and margins.
STEPS = 32
#: A last page filled less than this looks unfinished.
MIN_FILL = 0.9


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
    certifications: tuple[Item, ...]  # last, or right before the education
    paper: str = A4.paper
    #: The latest job title, never the one of the posting: only the US layout prints it
    headline: str = ""


@dataclass(frozen=True)
class Fitted:
    """A resume laid out for a number of pages."""

    pdf: bytes
    pages: int
    #: How much of the wanted pages is used: 1.0 is full, above 1.0 does not fit.
    fill: float
    #: How much of the last wanted page is used.
    last_page: float


def layout(resume: dict[str, Any], style: Style = A4) -> Layout:
    """The template's input, from a checked ``resume`` object, in the style of the job's
    country."""
    h = resume["header"]
    place, notice = style.location(h["location"]), style.notice(h["notice_period"])
    contact = [
        Contact(h["email"], f"mailto:{h['email']}") if h["email"] else None,
        Contact(style.phone(h["phone"], h["location"])) if h["phone"] else None,
        Contact(place) if place else None,
        *(Contact(bare_url(h[k]), h[k]) if h[k] else None for k in ("linkedin", "github")),
        Contact(bare_url(h["portfolio"]), h["portfolio"]) if h["portfolio"] else None,
        Contact(f"Notice period: {notice}") if notice else None,
    ]
    jobs = tuple(
        Item(
            j["title"],
            with_place(j["company"], j["location"]),
            _dates(j["start_date"], j["end_date"]),
            lines=style.lines(j["bullets"]),
        )
        for j in resume["experience"]
    )
    projects = tuple(
        Item(
            p["name"],
            bare_url(p["link"]) if p["link"] else "",
            note=", ".join(p["tech"]),
            lines=style.lines(p["bullets"]),
        )
        for p in resume["projects"]
    )
    education = tuple(
        Item(
            ", ".join(x for x in (e["degree"], e["field"]) if x),
            with_place(e["institution"], e["location"]),
            _dates(e["start_date"], e["end_date"]),
            lines=(grade(e["score"]),) if e["score"] else (),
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
    )
    return Layout(
        name=h["name"],
        contact=tuple(c for c in contact if c is not None),
        summary=style.text(resume["summary"]),
        skills=tuple(
            Group(g["category"], tuple(g["items"]))
            for g in resume["skills"]
            if g["items"] and style.keeps(g["category"])
        ),
        sections=tuple(s for s in sections if s.entries),
        achievements=style.lines(resume["achievements"]),
        certifications=certifications,
        paper=style.paper,
        headline=resume["experience"][0]["title"] if resume["experience"] else "",
    )


def _dates(start: str, end: str) -> str:
    return " - ".join(d for d in (start, end) if d)


def fit(resume: dict[str, Any], pages: int, style: Style = A4) -> Fitted:
    """The resume at the roomiest layout that keeps to ``pages``, or at the tightest one when
    nothing fits. The same resume always gives the same bytes.

    Text size and margins come first. Changing them moves words to new lines, so the end can
    jump; line spacing then moves it smoothly down to the foot of the page."""
    data = _Source(json.dumps(asdict(layout(resume, style))), style.template)
    size = _roomiest(lambda step: _end(data, step, 0)[0] <= pages)
    air = _roomiest(lambda step: _end(data, size, step)[0] <= pages)
    last, used = _end(data, size, air)
    pdf = _compiler(data, size, air).compile(format="pdf", timestamp=0)
    if not isinstance(pdf, bytes):
        raise RuntimeError("Typst returned no PDF")
    fill = (last - 1 + used) / pages
    return Fitted(pdf, last, fill, used if last == pages else float(last > pages))


def render_role(resume: dict[str, Any], pages: int, style: Style = A4) -> bytes:
    return fit(resume, pages, style).pdf


def _roomiest(fits: Callable[[int], bool]) -> int:
    """The highest step that fits; 0 when none does."""
    low, high = 0, STEPS
    while low < high:
        middle = (low + high + 1) // 2
        if fits(middle):
            low = middle
        else:
            high = middle - 1
    return low


@dataclass(frozen=True)
class _Source:
    resume: str  # JSON
    template: str


@cache
def _fonts() -> typst.Fonts:
    """Never the fonts of the computer: a resume must look the same everywhere."""
    return typst.Fonts(include_system_fonts=False, font_paths=[FONTS])


def _compiler(data: _Source, size: int, air: int) -> typst.Compiler:
    return typst.Compiler(
        files("jobops.data").joinpath(data.template).read_bytes(),
        font_paths=_fonts(),
        sys_inputs={"resume": data.resume, "size": str(size / STEPS), "air": str(air / STEPS)},
    )


def _end(data: _Source, size: int, air: int) -> tuple[int, float]:
    """The page the resume ends on, and how far down that page it ends (0 to 1).

    Each query has its own compiler: one that has answered a query cannot make a PDF."""
    found = json.loads(_compiler(data, size, air).query("<end>", field="value", one=True))
    return int(found["page"]), float(found["used"])


__all__ = ["MIN_FILL", "Fitted", "Layout", "fit", "layout", "page_count", "render_role"]


def with_place(name: str, place: str) -> str:
    """``Example Corp, Pune``, with the place once when the name already ends with it."""
    if f", {name}".casefold().endswith(f", {place}".casefold()):
        return name
    return ", ".join(part for part in (name, place) if part)
