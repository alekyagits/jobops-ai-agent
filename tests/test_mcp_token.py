"""Every call to the MCP server must carry the secret token (JOB-89)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from authenticator import SECRET_KEY
from jobops.db import make_engine
from jobops.mcp_server import create_server, http_app
from jobops.settings import Settings
from jobops.tailor_helper import mcp_config

ROOT = Path(__file__).resolve().parents[1]
TOKEN = "test-token-" + "x" * 32
SERVER = "jobs.example.org"
GOOGLE = {
    "jobops_google_client_id": "test.apps.googleusercontent.com",
    "jobops_google_client_secret": "test-secret",
    "jobops_secret_key": SECRET_KEY,
}
INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}
ACCEPT = {"Accept": "application/json, text/event-stream"}


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


def call(token: str, headers: dict[str, str]) -> Any:
    app = http_app(create_server(make_engine(), "test-agent"), token=token)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        return client.post("/mcp", json=INITIALIZE, headers={**ACCEPT, **headers})


@pytest.mark.parametrize(
    ("headers", "problem"),
    [
        ({}, "no token"),
        ({"Authorization": "Bearer wrong-token"}, "a wrong token"),
        ({"Authorization": f"Bearer {TOKEN}x"}, "a wrong token"),
        ({"Authorization": TOKEN}, "a wrong token"),  # no "Bearer"
        ({"Authorization": f"Basic {TOKEN}"}, "a wrong token"),
    ],
)
def test_a_call_without_the_right_token_is_refused(
    headers: dict[str, str], problem: str, caplog: pytest.LogCaptureFixture
) -> None:
    response = call(TOKEN, headers)
    assert response.status_code == 403
    message = response.json()["error"]["message"]
    assert f"came with {problem}" in message and "JOBOPS_MCP_TOKEN" in message
    assert TOKEN not in response.text + caplog.text


@pytest.mark.parametrize("scheme", ["Bearer", "bearer"])
def test_a_call_with_the_token_is_answered(scheme: str) -> None:
    response = call(TOKEN, {"Authorization": f"{scheme} {TOKEN}"})
    assert response.status_code == 200
    assert response.json()["result"]["serverInfo"]["name"] == "jobops"


def test_without_a_token_the_check_is_off() -> None:
    assert call("", {}).status_code == 200


def test_the_token_is_checked_before_the_agent_switch() -> None:
    """A tool call from the right agent without the token never reaches the tools."""
    tools = {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}
    app = http_app(create_server(make_engine(), "test-agent"), token=TOKEN)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        response = client.post(
            "/mcp", json=tools, headers={**ACCEPT, "X-JobOps-Agent": "test-agent"}
        )
    assert response.status_code == 403


def test_a_token_is_needed_off_this_computer() -> None:
    with pytest.raises(ValidationError, match="JOBOPS_MCP_TOKEN is empty"):
        settings(jobops_app_url=f"https://{SERVER}", jobops_allowed_hosts=[SERVER])
    s = settings(
        jobops_app_url=f"https://{SERVER}",
        jobops_allowed_hosts=[SERVER],
        jobops_mcp_token=TOKEN,
        **GOOGLE,
    )
    assert s.jobops_mcp_token.get_secret_value() == TOKEN
    assert TOKEN not in repr(s)


def test_this_computer_needs_no_token() -> None:
    assert settings().jobops_mcp_token.get_secret_value() == ""


@pytest.mark.parametrize("token", ["short", "x" * 31, "has spaces " + "x" * 32, "x" * 257])
def test_a_weak_token_stops_the_app_at_start(token: str) -> None:
    with pytest.raises(ValidationError, match="at least 32"):
        settings(jobops_mcp_token=token)


def test_the_helper_sends_the_token() -> None:
    server: Any = mcp_config("test-agent", "http://127.0.0.1:8000", TOKEN)["mcpServers"]
    assert server["jobops"]["headers"] == {
        "X-JobOps-Agent": "test-agent",
        "Authorization": f"Bearer {TOKEN}",
    }


@pytest.mark.parametrize("before", ["", "JOBOPS_MCP_TOKEN=\n", "# JOBOPS_MCP_TOKEN=\n"])
def test_make_agent_creates_a_token_once_and_never_prints_it(tmp_path: Path, before: str) -> None:
    env = tmp_path / ".env"
    env.write_text(f"{before}LOG_LEVEL=INFO\n", encoding="utf-8")
    command = [sys.executable, str(ROOT / "scripts" / "set_agent.py"), "my-agent"]

    first = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)  # noqa: S603
    lines = env.read_text(encoding="utf-8").splitlines()
    tokens = [x.split("=", 1)[1] for x in lines if x.startswith("JOBOPS_MCP_TOKEN=")]
    assert len(tokens) == 1 and len(tokens[0]) >= 32
    assert tokens[0] not in first.stdout + first.stderr
    assert "new MCP token" in first.stdout
    assert settings(jobops_mcp_token=tokens[0])  # the settings accept it

    again = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, check=True)  # noqa: S603
    assert f"JOBOPS_MCP_TOKEN={tokens[0]}" in env.read_text(encoding="utf-8")
    assert "new MCP token" not in again.stdout


def test_compose_passes_the_token_to_the_app() -> None:
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert "JOBOPS_MCP_TOKEN: ${JOBOPS_MCP_TOKEN:-}" in compose
    assert json.dumps("JOBOPS_MCP_TOKEN") not in (ROOT / ".env.example").read_text("utf-8")
