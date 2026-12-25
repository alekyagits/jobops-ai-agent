"""The common posting schema every source maps into (R3.1, JOB-29).

Adapters return ``SourcePosting`` objects in each source's own terms. ``from_source``
turns one into a ``NormalizedPosting`` with the fields the rest of the pipeline uses:
title, company, locations, work mode, experience range, skills, description, apply URL
and posted date. The experience range comes from ``parse_experience`` (JOB-30), the
canonical locations and work mode from ``parse_location`` (JOB-31), and skills from the
title and description by ``extract_skills`` (JOB-37).
"""

from __future__ import annotations

import re
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, field_validator
from selectolax.lexbor import LexborHTMLParser

from jobops.postings.experience import parse_experience
from jobops.postings.location import WorkMode, parse_location
from jobops.sources.base import SourcePosting

#: Removed with their content: never useful in a job description, sometimes harmful.
DROP_TAGS = ("script", "style", "noscript", "iframe", "object", "embed", "form", "svg", "img")
#: Ending one of these starts a new line in the plain-text version.
BLOCK_END = re.compile(r"(<br\s*/?>|</(?:p|div|li|h[1-6]|tr|section|article)>)", re.I)
SAFE_URL = re.compile(r"^(https?:|mailto:)", re.I)


class NormalizedPosting(BaseModel):
    """One posting from one source, in the shared shape. Dedupe (JOB-32) merges these."""

    model_config = ConfigDict(frozen=True)

    source: str
    external_id: str
    company: str
    company_id: int | None = None
    title: str = Field(min_length=1)
    locations: tuple[str, ...] = ()
    work_mode: WorkMode = "unknown"
    experience_min: float | None = Field(default=None, ge=0)
    experience_max: float | None = Field(default=None, ge=0)
    skills: tuple[str, ...] = ()
    description_html: str | None = None
    description_text: str | None = None
    apply_url: str
    posted_at: datetime | None = None
    #: The user who added it by hand
    added_by: int | None = None

    @field_validator("title", "company")
    @classmethod
    def _squash_spaces(cls, value: str) -> str:
        return " ".join(value.split())


def from_source(posting: SourcePosting, company_id: int | None = None) -> NormalizedPosting:
    """Map an adapter's posting into the common schema, cleaning the description."""
    # Local: importing it here keeps `python -m jobops.postings.skills` free of a
    # double-import warning (the package imports this module).
    from jobops.postings.skills import extract_skills

    cleaned = clean_html(posting.description_html)
    text = html_to_text(cleaned)
    # The source's own field states the requirement; the text may mention other numbers.
    experience = parse_experience(posting.experience)
    if experience.min is None and experience.max is None:
        experience = parse_experience(posting.title, text)
    place = parse_location(posting.locations, posting.workplace_type, text)
    return NormalizedPosting(
        source=posting.source,
        external_id=posting.external_id,
        company=posting.company,
        company_id=company_id,
        title=posting.title,
        locations=place.labels,
        work_mode=place.work_mode,
        skills=extract_skills(posting.title, text),
        description_html=cleaned,
        experience_min=experience.min,
        experience_max=experience.max,
        description_text=text,
        apply_url=posting.url,
        posted_at=posting.posted_at,
    )


def clean_html(html: str | None) -> str | None:
    """Keep the structure of a description, drop everything risky or decorative.

    Removes scripts, styles, embeds, forms and images; strips every attribute except a
    safe ``href`` on links. Returns None when nothing readable is left.
    """
    if not html or not html.strip():
        return None
    tree = LexborHTMLParser(html)
    body = tree.body
    if body is None:
        return None
    for node in body.css(", ".join(DROP_TAGS)):
        node.decompose()
    for node in body.traverse():
        if not node.is_element_node:
            continue
        for key in list(node.attributes):
            value = node.attributes[key] or ""
            if not (node.tag == "a" and key == "href" and SAFE_URL.match(value.strip())):
                del node.attrs[key]
    if not body.text(strip=True):
        return None
    return (body.inner_html or "").strip() or None


def html_to_text(html: str | None) -> str | None:
    """Readable plain text: one line per block, bullets for list items, no extra blanks."""
    if not html:
        return None
    # Newlines in HTML source are just spaces; real breaks come from the block tags.
    marked = re.sub(r"\s+", " ", html)
    marked = re.sub(r"<li\b[^>]*>", lambda m: m.group(0) + "- ", marked, flags=re.I)
    marked = BLOCK_END.sub(lambda m: m.group(0) + "\n", marked)
    body = LexborHTMLParser(marked).body
    if body is None:
        return None
    lines = [" ".join(line.split()) for line in body.text(separator="").splitlines()]
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return text or None
