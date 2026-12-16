"""The MCP server (JOB-42): a real client scores a posting over HTTP, and only locally."""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
import uvicorn
import yaml
from mcp import Client
from mcp.client.client import ConnectMode
from mcp_types import CallToolResult, TextContent
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.orm import Session

from jobops import mcp_server
from jobops.db.models import AgentScore, Posting, Profile
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.scoring.prescore import score_stale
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
def url(db: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The whole app on a free local port, as uvicorn serves it."""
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


@pytest.fixture
def errors(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Tools whose failures were counted."""
    counted: list[str] = []

    class Counter:
        def add(self, amount: int, attributes: dict[str, str]) -> None:
            counted.extend([attributes["tool"]] * amount)

    monkeypatch.setattr(mcp_server, "tool_errors", Counter())
    return counted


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
    async with Client(url, mode=mode) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert set(tools) == mcp_server.TOOLS

        profile = await call(client, "get_profile", profile="example")
        assert profile["target_roles"] and "name" not in profile
        assert (await call(client, "get_experience_bank", profile="example"))["entries"]

        work = await call(client, "list_unscored_postings", profile="example", limit=5)
        assert "Rate four dimensions" in work["instructions"]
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
        assert saved == f"saved the score for posting {best}"
        left = await call(client, "list_unscored_postings", profile="example")
        assert [p["title"] for p in left["postings"]] == ["Account Executive"]

    with Session(db) as s:
        row = s.scalars(select(AgentScore)).one()
        assert (row.posting_id, row.total, row.model) == (best, 91.0, "test-model")


async def test_tools_tell_the_agent_what_to_send_and_which_are_safe(url: str) -> None:
    async with Client(url) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    schema = json.dumps(tools["submit_score"].input_schema)
    assert all(field in schema for field in GOOD)
    for name, tool in tools.items():
        assert tool.description and tool.annotations
        assert tool.annotations.read_only_hint is (name != "submit_score")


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
    async with Client(url) as client:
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
    async with Client(url) as client:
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


async def test_a_crash_is_counted_but_keeps_its_details(
    url: str, errors: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object) -> None:
        raise RuntimeError("password=hunter2")

    monkeypatch.setattr(mcp_server, "find_profile", broken)
    async with Client(url) as client:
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
