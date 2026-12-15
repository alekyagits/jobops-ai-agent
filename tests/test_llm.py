"""The LLM interface: one job works with any backend, and results are always checked."""

from __future__ import annotations

import ast
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ConfigDict, Field

import jobops
from jobops.llm import (
    Author,
    LLMBackend,
    LLMJob,
    ResultRejected,
    UnknownTask,
    WorkReport,
    make_backend,
)
from jobops.llm.agent import AgentMCPBackend

SRC = Path(jobops.__file__).parent
AUTHOR = Author(agent="test-agent", model="test-model")


class Verdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    score: int = Field(ge=0, le=100)
    reason: str = Field(min_length=1)


class RateJob(LLMJob[Verdict]):
    """A stand-in for scoring: rate postings kept in a dict."""

    kind = "rate"
    instructions = "Rate the posting from 0 to 100."

    def __init__(self) -> None:
        self.postings = {"1": "SRE", "2": "QA Engineer", "3": "Sales Lead"}
        self.saved: dict[str, tuple[Verdict, Author]] = {}

    @property
    def result_type(self) -> type[Verdict]:
        return Verdict

    def pending(self, limit: int) -> list[str]:
        return [k for k in self.postings if k not in self.saved][:limit]

    def context(self, key: str) -> Mapping[str, Any]:
        if key not in self.postings:
            raise UnknownTask(f"no posting {key}")
        return {"title": self.postings[key]}

    def save(self, key: str, result: Verdict, author: Author) -> None:
        self.context(key)
        self.saved[key] = (result, author)


class FakeApiBackend(LLMBackend):
    """What a hosted backend would look like: it calls the model itself."""

    name = "fake-api"

    def work(self, kind: str, limit: int) -> WorkReport:
        report = WorkReport()
        for key in self.pending(kind, limit):
            title = self.task(kind, key).context["title"]
            answer = {"score": 500 if "Sales" in title else 80, "reason": f"{title} fits"}
            try:
                self.accept(kind, key, answer, AUTHOR)
                report.done += 1
            except ResultRejected as exc:
                report.failed.append(f"{key}: {exc}")
        return report


def test_agent_backend_leaves_the_work_waiting() -> None:
    job = RateJob()
    backend = make_backend([job])
    assert isinstance(backend, AgentMCPBackend)
    assert backend.work("rate", 2) == WorkReport(waiting=2)
    assert job.saved == {}


def test_a_session_pulls_tasks_and_returns_results() -> None:
    job = RateJob()
    backend = make_backend([job])

    key = backend.pending("rate", 1)[0]
    task = backend.task("rate", key)
    assert (task.kind, task.key, task.context) == ("rate", "1", {"title": "SRE"})
    assert task.instructions == RateJob.instructions
    assert set(task.result_schema["properties"]) == {"score", "reason"}

    backend.accept("rate", key, {"score": 90, "reason": "Kubernetes"}, AUTHOR)
    assert job.saved["1"] == (Verdict(score=90, reason="Kubernetes"), AUTHOR)
    # A new session, with a new backend, carries on where this one stopped.
    assert make_backend([job]).pending("rate", 10) == ["2", "3"]


def test_the_same_job_runs_on_an_api_backend() -> None:
    job = RateJob()
    report = FakeApiBackend([job]).work("rate", 10)
    assert (report.done, report.waiting) == (2, 0)
    assert len(report.failed) == 1 and report.failed[0].startswith("3: result rejected: score")
    assert set(job.saved) == {"1", "2"}


@pytest.mark.parametrize(
    ("payload", "problem"),
    [
        ({"score": 90}, "reason: Field required"),
        ({"score": 101, "reason": "x"}, "score: Input should be less than or equal to 100"),
        ({"score": 1, "reason": "x", "extra": 1}, "extra: Extra inputs are not permitted"),
        ("SECRET", "result: Input should be a valid dictionary"),
    ],
)
def test_a_bad_result_is_rejected_with_the_reason(payload: object, problem: str) -> None:
    job = RateJob()
    with pytest.raises(ResultRejected) as err:
        make_backend([job]).accept("rate", "1", payload, AUTHOR)
    assert any(p.startswith(problem) for p in err.value.problems)
    assert "SECRET" not in str(err.value)
    assert job.saved == {}


def test_unknown_kind_and_unknown_task() -> None:
    backend = make_backend([RateJob()])
    with pytest.raises(UnknownTask, match="no 'tailor' work; known: \\['rate'\\]"):
        backend.pending("tailor", 1)
    with pytest.raises(UnknownTask, match="no posting 9"):
        backend.task("rate", "9")
    with pytest.raises(UnknownTask, match="no posting 9"):
        backend.accept("rate", "9", {"score": 1, "reason": "x"}, AUTHOR)


def test_bad_setup_is_refused() -> None:
    with pytest.raises(ValueError, match="two jobs of kind 'rate'"):
        make_backend([RateJob(), RateJob()])
    with pytest.raises(ValueError, match="at least 1"):
        make_backend([RateJob()]).pending("rate", 0)
    with pytest.raises(ResultRejected, match="agent and model"):
        Author(agent="test-agent", model=" ")


#: Only code inside jobops/llm may know about these.
MODEL_SDKS = {"anthropic", "cohere", "google", "langchain", "litellm", "mistralai", "openai"}


def forbidden_imports(source: str) -> list[str]:
    """Imports that tie a module to one backend: the agent module or a model SDK."""
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        names: list[str] = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom) and node.module:
            names = [node.module, *(f"{node.module}.{a.name}" for a in node.names)]
        for name in names:
            if name.split(".")[0] in MODEL_SDKS or name.startswith("jobops.llm.agent"):
                found.append(name)
    return found


def test_the_import_check_works() -> None:
    assert forbidden_imports("from jobops.llm import LLMJob, make_backend") == []
    for bad in (
        "from jobops.llm.agent import AgentMCPBackend",
        "from jobops.llm import agent",
        "import litellm",
        "def f():\n    from openai import OpenAI",
    ):
        assert forbidden_imports(bad), bad


def test_code_outside_the_package_depends_only_on_the_interface() -> None:
    """Acceptance: scoring and tailoring never name a backend or a model SDK."""
    bad = {
        str(path.relative_to(SRC)): found
        for path in SRC.rglob("*.py")
        if "llm" not in path.relative_to(SRC).parts
        and (found := forbidden_imports(path.read_text(encoding="utf-8")))
    }
    assert bad == {}
