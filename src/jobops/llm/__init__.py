"""All LLM work goes through here (JOB-41). See docs/adr/0005-one-interface-for-llm-work.md.

Scoring and tailoring describe their work as an ``LLMJob`` and call ``make_backend``. They
never import a concrete backend or a model SDK (checked by tests), so an API backend can
replace the agent session without touching them.
"""

from __future__ import annotations

from collections.abc import Iterable

from jobops.llm.agent import AgentMCPBackend
from jobops.llm.base import (
    AnyJob,
    Author,
    LLMBackend,
    LLMJob,
    ResultRejected,
    Task,
    UnknownTask,
    WorkReport,
)


def make_backend(jobs: Iterable[AnyJob]) -> LLMBackend:
    """The backend this installation uses. Phase 1 has one: an agent session over MCP."""
    return AgentMCPBackend(jobs)


__all__ = [
    "AnyJob",
    "Author",
    "LLMBackend",
    "LLMJob",
    "ResultRejected",
    "Task",
    "UnknownTask",
    "WorkReport",
    "make_backend",
]
