"""What the model gets besides its instructions: the user message (JOB-71).

The message holds three inputs in the tags the prompts refer to: ``base_resume`` (text read
from the person's .docx for the role), ``job_description`` and ``data_bank`` (the experience
bank). Contact lines are taken out of the base resume first: a model never sees an email
address, a phone number or a profile link, and JobOps puts the real ones back afterwards.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from io import BytesIO
from pathlib import Path
from typing import Any

from docx import Document
from docx.table import Table
from docx.text.paragraph import Paragraph

from jobops.db.models import ExperienceEntry, Posting
from jobops.postings.work_rules import Rule

EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
PHONE = re.compile(r"(?<!\d)\+?\d[\d ()-]{8,}\d(?!\d)")
LINK = re.compile(r"\b(?:https?://|www\.)\S+|\b(?:linkedin|github)\.com/\S*", re.IGNORECASE)


def docx_text(source: Path | bytes) -> str:
    """The text of a .docx, paragraphs and table cells in document order, one per line."""
    doc = Document(BytesIO(source) if isinstance(source, bytes) else str(source))
    lines: list[str] = []
    for block in doc.iter_inner_content():
        lines.extend(_block_lines(block))
    return "\n".join(line for line in lines if line)


def _block_lines(block: Paragraph | Table) -> Iterable[str]:
    if isinstance(block, Paragraph):
        yield block.text.strip()
        return
    for row in block.rows:
        cells: list[str] = []
        for cell in row.cells:
            text = " ".join(p.text.strip() for p in cell.paragraphs if p.text.strip())
            if text and text not in cells:  # merged cells repeat their text
                cells.append(text)
        yield " | ".join(cells)


def strip_contacts(text: str, name: str) -> str:
    """The base resume without the person's name line and without contact details."""
    kept: list[str] = []
    for line in text.splitlines():
        if line.strip().casefold() == name.strip().casefold():
            continue
        cleaned = LINK.sub("", PHONE.sub(_phone, EMAIL.sub("", line)))
        cleaned = re.sub(r"(\s*[|,•·]\s*)+$", "", re.sub(r"^(\s*[|,•·]\s*)+", "", cleaned))
        if line.strip() and not cleaned.strip(" |,•·:"):
            continue  # the line held only contact details
        kept.append(cleaned.rstrip())
    return "\n".join(kept).strip()


def _phone(match: re.Match[str]) -> str:
    """A phone number has 10 digits or more; "2021 - 2025" is a date range, not a phone."""
    return "" if sum(c.isdigit() for c in match.group()) >= 10 else match.group()


def data_bank(entries: Sequence[ExperienceEntry]) -> list[dict[str, Any]]:
    """The experience bank as the model sees it: every entry, with employers and dates, so
    it can match the base resume. Project links are left out."""
    return [
        {
            "id": e.entry_id,
            "kind": e.kind,
            "parent": e.parent_entry_id,
            "text": e.text,
            "skills": list(e.skills),
            "metric": e.metric,
            **{k: e.details[k] for k in ("company", "start", "end", "level") if k in e.details},
        }
        for e in sorted(entries, key=lambda e: e.entry_id)
    ]


def job_description(posting: Posting, rules: Sequence[Rule] = ()) -> str:
    """The posting as one text, as a person would read it. The rules on who may take the job
    come first, so that they end up in the knockout warnings."""
    head = [
        posting.title,
        posting.company_name,
        ", ".join(posting.locations),
        f"Work mode: {posting.work_mode}" if posting.work_mode != "unknown" else "",
        *(f"Possible knockout: {rule.label}" for rule in rules),
    ]
    return "\n".join([*(h for h in head if h), "", posting.description_text or ""]).strip()


def user_message(base_resume: str, description: str, bank: Sequence[dict[str, Any]]) -> str:
    """The user message, in the exact shape the prompt pack's README gives."""
    return (
        f"<base_resume>\n{base_resume}\n</base_resume>\n\n"
        f"<job_description>\n{description}\n</job_description>\n\n"
        f"<data_bank>\n{json.dumps(list(bank), ensure_ascii=False, indent=1)}\n</data_bank>\n\n"
        "Tailor the resume for this job. Return only the JSON object."
    )
