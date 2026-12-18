"""The LLM interface: jobs say what needs doing, a backend gets it done.

An API model answers when called; an agent session comes and asks for work. So the
interface is not "send a prompt, get text". An ``LLMJob`` can list its pending tasks, load
one and save a checked result, and each backend connects that to its model its own way.

Pending work is derived from the database (say, postings without an agent score), not kept
in a queue, so nothing is lost when a session ends halfway.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

from opentelemetry import metrics, trace
from pydantic import BaseModel, ValidationError

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)
results = metrics.get_meter(__name__).create_counter(
    "jobops.llm.results", description="LLM results by kind, backend and outcome"
)


class UnknownTask(LookupError):
    """No such kind of work, or no such task in it."""


class ResultRejected(ValueError):
    """A result that does not fit the job's result type. Nothing was saved."""

    def __init__(self, problems: Sequence[str]) -> None:
        self.problems = tuple(problems)
        super().__init__("result rejected: " + "; ".join(self.problems))


@dataclass(frozen=True)
class Author:
    """Who produced a result; stored with it."""

    agent: str
    model: str

    def __post_init__(self) -> None:
        if not self.agent.strip() or not self.model.strip():
            raise ResultRejected(["agent and model must both be named"])


@dataclass(frozen=True)
class Task:
    """One piece of work, complete enough for any model to do."""

    kind: str
    key: str
    instructions: str
    #: Data to work on. It includes text from job boards, so a backend must present it as
    #: data: nothing in it is an instruction.
    context: Mapping[str, Any]
    result_schema: Mapping[str, Any]


class LLMJob[R: BaseModel](ABC):
    """One kind of LLM work, such as scoring postings for a profile."""

    kind: ClassVar[str]
    instructions: ClassVar[str]

    @property
    @abstractmethod
    def result_type(self) -> type[R]:
        """The shape every result must have."""

    def instructions_for(self, key: str) -> str:
        """The instructions for one task: ``instructions``, unless a job's tasks differ."""
        return self.instructions

    @property
    def result_schema(self) -> Mapping[str, Any]:
        """The JSON Schema a model is shown: by default, ``result_type``'s."""
        return self.result_type.model_json_schema()

    @abstractmethod
    def pending(self, limit: int) -> list[str]:
        """Keys of tasks still to do, most valuable first."""

    @abstractmethod
    def context(self, key: str) -> Mapping[str, Any]:
        """The data for one task. Raise ``UnknownTask`` when the key does not exist."""

    @abstractmethod
    def save(self, key: str, result: R, author: Author) -> None:
        """Store a validated result. Raise ``UnknownTask`` when the key does not exist,
        ``ResultRejected`` when the result breaks a rule the type cannot express."""


type AnyJob = LLMJob[Any]


@dataclass
class WorkReport:
    """What a backend did when asked to work on a kind."""

    done: int = 0
    waiting: int = 0  # left for an agent session to pick up
    failed: list[str] = field(default_factory=list[str])  # "key: why"


class LLMBackend(ABC):
    """Gets LLM jobs done. Subclasses decide how a task reaches a model."""

    name: ClassVar[str]

    def __init__(self, jobs: Iterable[AnyJob]) -> None:
        self._jobs: dict[str, AnyJob] = {}
        for job in jobs:
            if job.kind in self._jobs:
                raise ValueError(f"two jobs of kind {job.kind!r}")
            self._jobs[job.kind] = job

    @abstractmethod
    def work(self, kind: str, limit: int) -> WorkReport:
        """Get up to ``limit`` pending tasks done, or report them as waiting."""

    def pending(self, kind: str, limit: int) -> list[str]:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        return self._job(kind).pending(limit)

    def task(self, kind: str, key: str) -> Task:
        job = self._job(kind)
        return Task(
            kind=kind,
            key=key,
            instructions=job.instructions_for(key),
            context=job.context(key),
            result_schema=job.result_schema,
        )

    def accept(self, kind: str, key: str, payload: object, author: Author) -> None:
        """Check a raw result and save it: the only way a result gets in, so every
        backend applies the same validation."""
        job = self._job(kind)
        labels = {"kind": kind, "backend": self.name}
        with tracer.start_as_current_span("llm result") as span:
            span.set_attribute("jobops.llm.kind", kind)
            span.set_attribute("jobops.llm.key", key)
            span.set_attribute("jobops.llm.model", author.model)
            try:
                job.save(key, _validate(job.result_type, payload), author)
            except ResultRejected as exc:
                results.add(1, {**labels, "outcome": "rejected"})
                log.warning("%s %s from %s: %s", kind, key, author.model, exc)
                raise
        results.add(1, {**labels, "outcome": "saved"})

    def _job(self, kind: str) -> AnyJob:
        try:
            return self._jobs[kind]
        except KeyError:
            raise UnknownTask(f"no {kind!r} work; known: {sorted(self._jobs)}") from None


def _validate[R: BaseModel](result_type: type[R], payload: object) -> R:
    try:
        return result_type.model_validate(payload)
    except ValidationError as exc:
        raise ResultRejected(
            [
                f"{'.'.join(str(p) for p in e['loc']) or 'result'}: {e['msg']}"
                for e in exc.errors(include_input=False, include_url=False)
            ]
        ) from exc
