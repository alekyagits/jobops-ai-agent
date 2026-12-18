"""Reading a model's answer: one JSON object that fits ``resume_output.schema.json``."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any

from jsonschema import Draft202012Validator, ValidationError

from jobops.role_tailoring.prompts import output_schema

FENCE = re.compile(r"^\s*```[\w-]*[ \t]*\n(?P<body>.*?)\n?[ \t]*```\s*$", re.DOTALL)
MAX_PROBLEMS = 20


class OutputInvalid(ValueError):
    """An answer that is not one valid JSON object for the schema, with every problem."""

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("; ".join(problems))


def strip_fences(raw: str) -> str:
    """The answer without a Markdown code fence around it, if it has one."""
    match = FENCE.match(raw)
    return match.group("body") if match else raw.strip()


def parse_output(raw: str | Mapping[str, Any]) -> dict[str, Any]:
    """The answer as a dict. Raises ``OutputInvalid`` when it is not JSON, not an object or
    does not fit the schema."""
    if isinstance(raw, Mapping):
        data: object = dict(raw)
    else:
        try:
            data = json.loads(strip_fences(raw))
        except json.JSONDecodeError as exc:
            raise OutputInvalid([f"not valid JSON: {exc.msg} (line {exc.lineno})"]) from exc
    if not isinstance(data, dict):
        raise OutputInvalid(["the answer must be one JSON object"])
    found: dict[str, Any] = data  # pyright: ignore[reportUnknownVariableType]
    problems = schema_problems(found)
    if problems:
        raise OutputInvalid(problems)
    return found


def schema_problems(data: Mapping[str, Any]) -> list[str]:
    """Where ``data`` breaks the schema, one line per problem, in document order."""
    validator = Draft202012Validator(output_schema())
    found: list[ValidationError] = list(validator.iter_errors(data))  # pyright: ignore[reportUnknownMemberType]
    errors = sorted(found, key=lambda e: [str(p) for p in e.absolute_path])
    problems = [
        f"{'.'.join(str(p) for p in e.absolute_path) or 'output'}: {e.message[:200]}"
        for e in errors
    ]
    if len(problems) > MAX_PROBLEMS:
        problems = [*problems[:MAX_PROBLEMS], f"and {len(problems) - MAX_PROBLEMS} more"]
    return problems
