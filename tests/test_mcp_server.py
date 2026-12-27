"""The MCP server (JOB-42): a real client scores a posting over HTTP, and only locally."""

from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncGenerator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
import uvicorn
import yaml
from mcp import Client
from mcp.client.client import ConnectMode
from mcp.client.streamable_http import streamable_http_client
from mcp_types import CallToolResult, TextContent
from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.orm import Session

from jobops import mcp_server
from jobops.db.models import AgentScore, BaseResume, Posting, Profile, RoleResume, TailoredOutput
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.scoring.prescore import score_stale
from jobops.settings import Settings, get_settings
from jobops.telemetry import ContextFilter
from jobops.web import app as web_app

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).parents[1]
GOOD: dict[str, Any] = {
    "role_fit": {"rating": 90, "note": "SRE work"},
    "skills": {"rating": 80, "note": "Kubernetes yes, Go no"},
    "experience": {"rating": 100, "note": "1-3 years fits"},
    "location": {"rating": 100, "note": "Hyderabad, hybrid"},
    "why": "A junior SRE role on the stack you know.",
    "matched_skills": ["Kubernetes", "Python"],
    "missing_skills": ["Go"],
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def db(engine: Engine) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            s.execute(delete(Posting))
            s.execute(delete(Profile))
            s.commit()

    wipe()
    sync_profiles(engine, [ROOT / "profiles" / "example.yaml"])
    now = datetime.now(UTC)
    store_postings(
        engine,
        [
            NormalizedPosting(
                source="greenhouse",
                external_id=str(i),
                company="Example Corp",
                title=title,
                locations=("Hyderabad, India",),
                work_mode="hybrid",
                experience_min=1,
                experience_max=3,
                skills=("Kubernetes", "Python"),
                description_text=f"We need a {title}.",
                apply_url=f"https://boards.example.com/{i}",
                posted_at=now - timedelta(days=1),
            )
            for i, title in enumerate(["Site Reliability Engineer", "Account Executive"])
        ],
    )
    score_stale(engine)
    yield engine
    wipe()


@pytest.fixture
def active_agent() -> str:
    """JOBOPS_AGENT for the app; parametrize it to test the switch."""
    return "test-agent"


@pytest.fixture
def url(db: Engine, monkeypatch: pytest.MonkeyPatch, active_agent: str) -> Iterator[str]:
    """The whole app on a free local port, as uvicorn serves it."""
    monkeypatch.setenv("JOBOPS_AGENT", active_agent)
    get_settings.cache_clear()
    monkeypatch.setattr(web_app, "make_engine", lambda: db)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(web_app.create_app(), host="127.0.0.1", port=port, log_config=None)
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "the app did not start"
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}/mcp"
    server.should_exit = True
    thread.join(timeout=15)
    get_settings.cache_clear()


@pytest.fixture
def errors(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Tools whose failures were counted."""
    counted: list[str] = []

    class Counter:
        def add(self, amount: int, attributes: dict[str, str]) -> None:
            counted.extend([attributes["tool"]] * amount)

    monkeypatch.setattr(mcp_server, "tool_errors", Counter())
    return counted


@asynccontextmanager
async def connect(
    url: str, mode: ConnectMode = "auto", agent: str | None = "test-agent"
) -> AsyncGenerator[Client]:
    """A client that names itself the way an agent's settings do."""
    headers = {mcp_server.AGENT_HEADER: agent} if agent is not None else {}
    async with (
        httpx.AsyncClient(headers=headers) as http,
        Client(streamable_http_client(url, http_client=http), mode=mode) as client,
    ):
        yield client


async def call(client: Client, tool: str, **arguments: Any) -> Any:
    """The tool's result as data; fails the test when the tool reports an error."""
    result = await client.call_tool(tool, arguments)
    assert not result.is_error, text(result)
    return json.loads(text(result)) if text(result).startswith("{") else text(result)


def text(result: CallToolResult) -> str:
    return "".join(c.text for c in result.content if isinstance(c, TextContent))


# "legacy" is the handshake clients used before the 2026-07-28 protocol version.
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_a_session_scores_a_posting(url: str, db: Engine, mode: ConnectMode) -> None:
    async with connect(url, mode=mode) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == mcp_server.TOOLS

        profile = await call(client, "get_profile", profile="example")
        assert profile["target_roles"] and "name" not in profile
        assert (await call(client, "get_experience_bank", profile="example"))["entries"]

        work = await call(client, "list_unscored_postings", profile="example", limit=5)
        assert "Rate four dimensions" in work["instructions"]
        assert "one at a time" in work["instructions"]
        assert [p["title"] for p in work["postings"]] == [
            "Site Reliability Engineer",
            "Account Executive",
        ]
        best = work["postings"][0]["posting_id"]
        posting = await call(client, "get_posting", posting_id=best)
        assert posting["description"] == "We need a Site Reliability Engineer."

        saved = await call(
            client,
            "submit_score",
            profile="example",
            posting_id=best,
            result=GOOD,
            agent="test-agent",
            model="test-model",
        )
        assert saved == f"saved the score for posting {best}: total 91.0 of 100"
        left = await call(client, "list_unscored_postings", profile="example")
        assert [p["title"] for p in left["postings"]] == ["Account Executive"]

    with Session(db) as s:
        row = s.scalars(select(AgentScore)).one()
        assert (row.posting_id, row.total, row.model) == (best, 91.0, "test-model")


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_the_score_jobs_prompt_starts_a_session(url: str, mode: ConnectMode) -> None:
    async def ask(client: Client, **arguments: str) -> str:
        [message] = (await client.get_prompt("score-jobs", arguments)).messages
        assert isinstance(message.content, TextContent)
        return message.content.text

    async with connect(url, mode=mode) as client:
        assert [p.name for p in (await client.list_prompts()).prompts] == [
            "score-jobs",
            "tailor",
            "tailor-for-role",
        ]
        default = await ask(client, profile="example")
        assert "'example'" in default and "limit" not in default
        assert "limit 5" in await ask(client, profile="example", limit="5")
        names = {t.name for t in (await client.list_tools()).tools}
        assert {w for w in names if w in default} == names - {
            "get_posting",
            "submit_score",
            "get_tailoring_task",
            "submit_tailored_output",
            "get_role_tailoring_task",
            "submit_role_tailored_output",
        }


@pytest.fixture
def limit_of_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBOPS_SCORE_LIMIT", "1")


@pytest.mark.usefixtures("limit_of_one")
async def test_the_default_number_of_postings_is_a_setting(url: str) -> None:
    async with connect(url) as client:
        default = await call(client, "list_unscored_postings", profile="example")
        named = await call(client, "list_unscored_postings", profile="example", limit=2)
    assert (len(default["postings"]), len(named["postings"])) == (1, 2)


def test_a_session_takes_thirty_postings_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JOBOPS_SCORE_LIMIT", raising=False)
    assert Settings(_env_file=None).jobops_score_limit == 30  # pyright: ignore[reportCallIssue]


async def test_tools_tell_the_agent_what_to_send_and_which_are_safe(url: str) -> None:
    async with connect(url) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    schema = json.dumps(tools["submit_score"].input_schema)
    assert all(field in schema for field in GOOD)
    for name, tool in tools.items():
        assert tool.description and tool.annotations
        assert tool.annotations.read_only_hint is (not name.startswith("submit_"))


@pytest.mark.parametrize(
    ("tool", "arguments", "message"),
    [
        ("get_profile", {"profile": "nobody"}, "no such profile: 'nobody'; known: example"),
        ("get_experience_bank", {"profile": "nobody"}, "no such profile"),
        ("list_unscored_postings", {"profile": "nobody"}, "no such profile"),
        ("list_unscored_postings", {"profile": "example", "limit": 0}, "greater than or equal"),
        ("get_posting", {"posting_id": 999999}, "no open posting with id '999999'"),
        ("get_posting", {}, "Field required"),
        ("no_such_tool", {}, "Unknown tool"),
    ],
)
async def test_errors_are_explained_and_counted(
    url: str, errors: list[str], tool: str, arguments: dict[str, Any], message: str
) -> None:
    async with connect(url) as client:
        result = await client.call_tool(tool, arguments)
    assert result.is_error and message in text(result)
    assert errors == [tool if tool in mcp_server.TOOLS else "unknown"]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"result": {**GOOD, "why": ""}}, "result.why"),
        ({"result": {k: v for k, v in GOOD.items() if k != "skills"}}, "result.skills"),
        ({"result": {**GOOD, "missing_skills": ["python"]}}, "both matched and missing"),
        ({"model": " "}, "agent and model must both be named"),
        ({"posting_id": 999999}, "no open posting"),
    ],
)
async def test_a_bad_score_is_not_saved(
    url: str, db: Engine, errors: list[str], change: dict[str, Any], message: str
) -> None:
    async with connect(url) as client:
        work = await call(client, "list_unscored_postings", profile="example", limit=1)
        arguments = {
            "profile": "example",
            "posting_id": work["postings"][0]["posting_id"],
            "result": GOOD,
            "agent": "test-agent",
            "model": "test-model",
            **change,
        }
        result = await client.call_tool("submit_score", arguments)
    assert result.is_error and message in text(result)
    assert errors == ["submit_score"]
    with Session(db) as s:
        assert s.scalar(select(func.count()).select_from(AgentScore)) == 0


@pytest.mark.parametrize(
    ("active_agent", "agent", "message"),
    [
        ("test-agent", "other-agent", "switched to 'test-agent': this agent is 'other-agent'"),
        ("test-agent", None, "sends no name in the X-JobOps-Agent header"),
        ("off", "test-agent", "JobOps is switched off"),
        ("off", "off", "JobOps is switched off"),
    ],
)
@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_only_the_active_agent_may_call_tools(
    url: str, errors: list[str], mode: ConnectMode, agent: str | None, message: str
) -> None:
    async with connect(url, mode=mode, agent=agent) as client:
        assert (await client.list_tools()).tools  # it still connects
        result = await client.call_tool("get_profile", {"profile": "example"})
    assert result.is_error and message in text(result)
    assert errors == ["get_profile"]


def test_the_server_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JOBOPS_AGENT", raising=False)
    assert Settings(_env_file=None).jobops_agent == "off"  # pyright: ignore[reportCallIssue]


@pytest.mark.parametrize("before", ["", "JOBOPS_AGENT=off\n", "JOBOPS_AGENT=a\nJOBOPS_AGENT = b\n"])
def test_switching_changes_only_its_own_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, before: str
) -> None:
    others = (
        "# JOBOPS_AGENT is below\nPOSTGRES_PASSWORD=p=w #1\n\nLOG_LEVEL=INFO\n"
        f"JOBOPS_MCP_TOKEN={'k' * 43}\n"
    )
    env = tmp_path / ".env"
    env.write_text(before + others, encoding="utf-8")
    command = [sys.executable, str(ROOT / "scripts" / "set_agent.py")]
    for name, ok in [("my-agent", True), ("", False), ("My Agent", False), ("a\nB=1", False)]:
        done = subprocess.run(  # noqa: S603 - our own script
            [*command, name], cwd=tmp_path, capture_output=True, text=True
        )
        assert (done.returncode == 0) is ok, done.stderr
        assert env.read_text(encoding="utf-8") == f"{others}JOBOPS_AGENT=my-agent\n"
        assert "p=w" not in done.stdout + done.stderr


async def test_a_crash_is_counted_but_keeps_its_details(
    url: str, errors: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object) -> None:
        raise RuntimeError("password=hunter2")

    monkeypatch.setattr(mcp_server, "find_profile", broken)
    async with connect(url) as client:
        result = await client.call_tool("get_profile", {"profile": "example"})
    assert result.is_error and "hunter2" not in text(result)
    assert errors == ["get_profile"]


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Host": "jobs.example.com"}, 421),  # DNS rebinding
        ({"Origin": "https://evil.example.com"}, 403),
        ({}, 200),
    ],
)
async def test_only_local_requests_are_answered(
    url: str, headers: dict[str, str], status: int
) -> None:
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }
    accept = {"Accept": "application/json, text/event-stream"}
    async with httpx.AsyncClient() as http:
        response = await http.post(url, json=body, headers={**accept, **headers})
    assert response.status_code == status


async def test_the_rest_of_the_app_still_answers(url: str) -> None:
    base = url.removesuffix("/mcp")
    async with httpx.AsyncClient() as http:
        assert (await http.get(f"{base}/healthz")).status_code == 200
        assert (await http.get(f"{base}/nothing-here")).status_code == 404


def test_compose_publishes_every_port_on_this_computer_only() -> None:
    services = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))["services"]
    ports = [p for s in services.values() for p in s.get("ports", [])]
    assert any(p.endswith(":8000") for p in ports)
    assert all(p.startswith("127.0.0.1:") for p in ports)


RESUME: dict[str, Any] = {
    "summary": [],
    "sections": [
        {
            "entry_id": "proj-homelab",
            "bullets": [{"text": "Ran a 3-node cluster.", "bank_ids": ["b-homelab-k8s"]}],
        }
    ],
    "skills": [{"text": "Kubernetes", "bank_ids": ["s-kubernetes"]}],
    "notes": [{"text": "Stress the cluster.", "bank_ids": ["b-homelab-k8s"]}],
}


@pytest.mark.parametrize("bank_id", ["b-homelab-k8s", "b-made-up"])
async def test_a_tailored_resume_is_saved_only_when_it_traces(
    url: str, db: Engine, errors: list[str], bank_id: str
) -> None:
    result = {**RESUME, "notes": [{"text": "Stress the cluster.", "bank_ids": [bank_id]}]}
    async with connect(url) as client:
        work = await call(client, "list_unscored_postings", profile="example", limit=1)
        answer = await client.call_tool(
            "submit_tailored_output",
            {
                "profile": "example",
                "posting_id": work["postings"][0]["posting_id"],
                "result": result,
                "agent": "test-agent",
                "model": "test-model",
            },
        )
    with Session(db) as s:
        saved = s.scalar(select(func.count()).select_from(TailoredOutput))
        s.execute(delete(TailoredOutput))
        s.commit()
    if bank_id == "b-made-up":
        assert answer.is_error and "not in the experience bank: b-made-up" in text(answer)
        assert (saved, errors) == (0, ["submit_tailored_output"])
    else:
        assert "3 lines from 3 bank entries" in text(answer)
        assert "PDF (1 page): http://127.0.0.1:8000/jobs/" in text(answer)
        assert "no email" not in text(answer)
        assert (saved, errors) == (1, [])


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_the_tailor_prompt_leads_to_the_task(url: str, mode: ConnectMode) -> None:
    async with connect(url, mode=mode) as client:
        arguments = {"profile": "example", "job": "http://127.0.0.1:8000/jobs/7?profile=example"}
        [message] = (await client.get_prompt("tailor", arguments)).messages
        assert "get_tailoring_task" in str(message.content) and "/jobs/7" in str(message.content)

        work = await call(client, "list_unscored_postings", profile="example", limit=1)
        key = work["postings"][0]["posting_id"]
        task = await call(client, "get_tailoring_task", profile="example", posting_id=key)
        assert "submit_tailored_output" in task["instructions"]
        assert "do not add facts" in task["instructions"]
        assert task["posting"]["title"] == "Site Reliability Engineer"
        assert "b-homelab-k8s" in {e["id"] for e in task["experience_bank"]}
        for private in ("Asha", "asha@example.com", "00000", "Example University", "Acme"):
            assert private not in json.dumps(task)

        missing = await client.call_tool(
            "get_tailoring_task", {"profile": "example", "posting_id": 999999}
        )
        assert missing.is_error and "no open posting" in text(missing)


async def test_missing_contact_details_are_pointed_out(url: str, db: Engine) -> None:
    with Session(db) as s:
        s.execute(update(Profile).values(resume={"email": "asha@example.com"}))
        s.commit()
    async with connect(url) as client:
        work = await call(client, "list_unscored_postings", profile="example", limit=1)
        answer = await call(
            client,
            "submit_tailored_output",
            profile="example",
            posting_id=work["postings"][0]["posting_id"],
            result=RESUME,
            agent="test-agent",
            model="test-model",
        )
    with Session(db) as s:
        s.execute(delete(TailoredOutput))
        s.commit()
    assert "has no phone, education" in answer


async def test_log_lines_of_a_tool_call_name_the_posting(
    url: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.handler.addFilter(ContextFilter())
    async with connect(url) as client:
        await client.call_tool("get_posting", {"posting_id": 999999})
        await client.call_tool("get_profile", {"profile": "nobody"})
    found = {
        r.getMessage(): getattr(r, "posting_id", None)
        for r in caplog.records
        if r.name == "jobops.mcp_server"
    }
    assert found == {"mcp tool get_posting failed": 999999, "mcp tool get_profile failed": None}


async def test_a_role_resume_is_tailored_over_mcp(
    url: str, db: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    fixture = ROOT / "tests" / "fixtures" / "role_tailoring" / "devops_answer.json"
    with Session(db) as s:
        profile_id = s.scalars(select(Profile.id)).one()
        s.add(
            BaseResume(
                profile_id=profile_id,
                role="devops",
                text="Asha Example\nasha@example.com\nAcme Widgets (fictional)\n"
                "Cut CI time from 14 to 6 minutes.\nPython, GitLab CI, Docker",
                source_file="devops.docx",
                content_sha256="0" * 64,
            )
        )
        s.commit()
    async with connect(url) as client:
        work = await call(client, "list_unscored_postings", profile="example", limit=2)
        ids = {p["title"]: p["posting_id"] for p in work["postings"]}
        sre = ids["Site Reliability Engineer"]
        guessed = await client.call_tool(
            "get_role_tailoring_task", {"profile": "example", "posting_id": sre}
        )
        assert guessed.is_error and "no base resume for role 'sre'" in text(guessed)
        unknown = await client.call_tool(
            "get_role_tailoring_task",
            {"profile": "example", "posting_id": ids["Account Executive"]},
        )
        assert unknown.is_error and "cannot tell the role" in text(unknown)

        task = await call(
            client, "get_role_tailoring_task", profile="example", posting_id=sre, role="DevOps"
        )
        assert (task["role"], task["role_guessed_from_title"]) == ("devops", False)
        assert task["system_prompt"].startswith("# ") and "user_message" not in task
        assert (task["part"], task["parts"]) == (1, 2)
        names = {"profile": "example", "posting_id": sre, "role": "DevOps"}
        whole = (await call(client, "get_role_tailoring_task", **names, part=2))["user_message"]
        assert "<base_resume>" in whole and whole.endswith("Return only the JSON object.")
        assert "asha@example.com" not in whole
        monkeypatch.setattr(mcp_server, "PART_LENGTH", len(whole) // 2 + 1)  # a long job
        long = [await call(client, "get_role_tailoring_task", **names, part=n) for n in (1, 2, 3)]
        assert {p["parts"] for p in long} == {3}
        assert long[1]["user_message"] + long[2]["user_message"] == whole
        too_far = await client.call_tool("get_role_tailoring_task", {**names, "part": 4})
        assert too_far.is_error and "has 3 parts" in str(too_far.content)
        assert task["pages"] == 2 and "never estimate" in task["how_to_work"]
        assert task["job_matches"].keys() == {"in_both", "missing"}
        assert task["country"] == "India" and "United States" not in task["how_to_work"]

        arguments = {
            "profile": "example",
            "posting_id": sre,
            "role": "devops",
            "result": "```json\n" + fixture.read_text(encoding="utf-8") + "\n```",
            "agent": "test-agent",
            "model": "test-model",
        }
        short = await client.call_tool("submit_role_tailored_output", arguments)
        assert short.is_error and "Add true facts" in text(short)
        answer = await call(client, "submit_role_tailored_output", **arguments)
    with Session(db) as s:
        s.execute(delete(RoleResume))
        s.execute(delete(BaseResume))
        s.commit()
    assert f"PDF: http://127.0.0.1:8000/jobs/{sre}/role-resume.pdf?profile=example" in answer
    assert "keyword coverage 67%" in answer and "put back" in answer
