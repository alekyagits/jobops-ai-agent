"""The tools a job asks for that the person's own banks can prove (JOB-142).

JobOps compares the job description with the experience bank and the base resume itself, so a
resume is filled with matching facts at once and nobody has to be asked first. A tool counts
only when the person's own text names it. What the job names and they do not is ``missing``: it
stays off the resume.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any

from jobops.db.models import ExperienceEntry
from jobops.postings.skills import canonical_skill, search_skills


@dataclass(frozen=True)
class Tool:
    name: str  # as the person writes it, where their bank lists it
    proof: tuple[str, ...]  # ids of the bullets and projects that show it


@dataclass(frozen=True)
class Matches:
    tools: tuple[Tool, ...]  # most proof first
    missing: tuple[str, ...]

    def for_agent(self) -> dict[str, Any]:
        return {
            "in_both": [{"tool": t.name, "proof": list(t.proof)} for t in self.tools],
            "missing": list(self.missing),
        }


def find_matches(job: str, bank: Sequence[ExperienceEntry], base_resume: str) -> Matches:
    """``job`` is the title and the description of the posting."""
    listed = {_key(e.text): e.text for e in bank if e.kind == "skill"}
    wanted = {_key(name): name for name in search_skills(job)}
    # The bank can list a tool that the taxonomy does not know
    wanted |= {key: name for key, name in listed.items() if key not in wanted and _names(job, name)}
    proof: dict[str, list[str]] = {}
    for e in bank:
        if e.kind in ("bullet", "project"):
            for key in {_key(name) for name in (*search_skills(e.text), *e.skills)} | {
                key for key, name in listed.items() if _names(e.text, name)
            }:
                proof.setdefault(key, []).append(e.entry_id)
    known = listed.keys() | proof.keys() | {_key(name) for name in search_skills(base_resume)}
    tools = [
        Tool(listed.get(key, name), tuple(proof.get(key, ())))
        for key, name in wanted.items()
        if key in known
    ]
    return Matches(
        tuple(sorted(tools, key=lambda t: (-len(t.proof), t.name.casefold()))),
        tuple(name for key, name in wanted.items() if key not in known),
    )


def left_out(resume: dict[str, Any], matches: Matches) -> list[str]:
    """Matching tools that the resume does not name anywhere."""
    text = "\n".join(_texts(resume))
    found = {_key(name) for name in search_skills(text)}
    return [t.name for t in matches.tools if _key(t.name) not in found and not _names(text, t.name)]


def _texts(resume: dict[str, Any]) -> Iterable[str]:
    yield resume["summary"]
    for group in resume["skills"]:
        yield from group["items"]
    for item in (*resume["experience"], *resume["projects"]):
        yield from item["bullets"]
        yield from item.get("tech", ())
    yield from resume["achievements"]
    yield from (c["name"] for c in resume["certifications"])


def _key(name: str) -> str:
    return (canonical_skill(name) or name).casefold()


def _names(text: str, tool: str) -> bool:
    """Whether a text names a tool, as whole words. A one-letter name needs its own case."""
    flags = re.IGNORECASE if len(tool) > 2 else 0
    return re.search(rf"(?<![\w+#.-]){re.escape(tool)}(?![\w+#-])", text, flags) is not None
