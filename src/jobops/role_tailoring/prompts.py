"""Which instructions a model gets for which role (JOB-71).

The prompt files are the person's own and stay on their computer (JOB-73): one Markdown file
per role in ``JOBOPS_PROMPTS_DIR``, git-ignored and not in the image. They are sent word for
word; nothing here edits them.
"""

from __future__ import annotations

import json
import re
from functools import cache
from importlib.resources import files
from pathlib import Path
from typing import Any, Literal, get_args

from jobops.settings import get_settings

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

#: Titles about looking after databases. "Software Engineer - Databases" builds software, so
#: "database" alone does not count here, though the DBA filter of the job list shows it.
_DBA = (
    r"\b(dbas?"
    r"|databases? (?:(?:platform|performance|systems?) )?"
    r"(?:admin|administrator|administration|engineer|developer|architect|analyst|specialist"
    r"|consultant|manager|support|reliability|operations)"
    r"|(?:sql server|postgres|postgresql|mysql|oracle|mongodb) administrator"
    r"|sql developer)\b"
)
#: Job titles to roles, first match wins: the narrow roles before the broad ones.
_GUESSES: tuple[tuple[str, Role], ...] = (
    (r"\b(sre|site reliability)\b", "sre"),
    (_DBA, "dba"),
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


class MissingPrompt(ValueError):
    """A known role whose prompt file is not on this computer."""

    def __init__(self, role: Role, path: Path) -> None:
        super().__init__(
            f"no prompt file for role {role!r}: put {path.name} in the {path.parent.name} folder "
            "(JOBOPS_PROMPTS_DIR)"
        )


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


def prompts_dir() -> Path:
    return get_settings().jobops_prompts_dir


def instructions(role: Role) -> str:
    """The role's prompt file, word for word. Read each time, so an edit counts at once."""
    path = prompts_dir() / FILES[role]
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise MissingPrompt(role, path) from exc
    if not text.strip():
        raise MissingPrompt(role, path)
    return text


@cache
def output_schema() -> dict[str, Any]:
    """The JSON Schema every answer must fit."""
    schema: dict[str, Any] = json.loads(
        files("jobops.data").joinpath(SCHEMA_FILE).read_text(encoding="utf-8")
    )
    return schema
