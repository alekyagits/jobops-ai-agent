"""The prompt pack: which instructions a model gets for which role (JOB-71).

The files in ``jobops/data/prompts`` are sent word for word; nothing here edits them.
"""

from __future__ import annotations

import json
import re
from functools import cache
from importlib.resources import files
from typing import Any, Literal, get_args

type Role = Literal["sre", "devops", "developer", "software_engineer", "dba", "automation_engineer"]
ROLES: tuple[Role, ...] = get_args(Role.__value__)

#: Role, as the output names it, to its prompt file and its name for people.
FILES: dict[Role, str] = {
    "sre": "sre.md",
    "devops": "devops.md",
    "developer": "developer.md",
    "software_engineer": "software-engineer.md",
    "dba": "dba.md",
    "automation_engineer": "automation-engineer.md",
}
LABELS: dict[Role, str] = {
    "sre": "SRE",
    "devops": "DevOps",
    "developer": "Developer",
    "software_engineer": "Software Engineer",
    "dba": "DBA",
    "automation_engineer": "Automation Engineer",
}
SCHEMA_FILE = "resume_output.schema.json"

#: Job titles to roles, first match wins: the narrow roles before the broad ones.
_GUESSES: tuple[tuple[str, Role], ...] = (
    (r"\b(sre|site reliability)\b", "sre"),
    (r"\b(dba|database administrator|database admin)\b", "dba"),
    (r"\b(devops|dev ops|platform|infrastructure|cloud|release)\b", "devops"),
    (r"\b(automation|qa|quality|test|testing|sdet|rpa)\b", "automation_engineer"),
    (r"\b(developer|frontend|front end|backend|back end|full ?stack|mobile)\b", "developer"),
    (r"\b(software|sde|engineer)\b", "software_engineer"),
)
GUESSES: tuple[tuple[re.Pattern[str], Role], ...] = tuple(
    (re.compile(p, re.IGNORECASE), role) for p, role in _GUESSES
)


class UnknownRole(ValueError):
    """A role with no prompt file."""

    def __init__(self, name: str) -> None:
        super().__init__(f"no prompt for role {name!r}; known roles: {', '.join(ROLES)}")


def role_of(name: str) -> Role:
    """``"DevOps"``, ``"devops"`` and ``"software-engineer"`` all name a role."""
    key = re.sub(r"[\s-]+", "_", name.strip()).casefold()
    for role in ROLES:
        if key == role or key == re.sub(r"\s+", "_", LABELS[role]).casefold():
            return role
    raise UnknownRole(name)


def guess_role(title: str) -> Role | None:
    """The role a job title most likely asks for, or ``None``."""
    return next((role for pattern, role in GUESSES if pattern.search(title)), None)


def instructions(role: Role) -> str:
    """The role's prompt file, word for word."""
    return _read(FILES[role])


@cache
def output_schema() -> dict[str, Any]:
    """The JSON Schema every answer must fit."""
    schema: dict[str, Any] = json.loads(_read(SCHEMA_FILE))
    return schema


def _read(name: str) -> str:
    return files("jobops.data").joinpath("prompts", name).read_text(encoding="utf-8")
