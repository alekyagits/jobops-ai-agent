"""The app's address and allowed host names are settings, for running it on a server (JOB-88)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from authenticator import SECRET_KEY
from jobops.db import make_engine
from jobops.mcp_server import create_server, http_app
from jobops.settings import LOCAL_HOSTS, LOCAL_URL, Settings, get_settings
from jobops.tailor_helper import mcp_config
from jobops.web.guards import local_only

SERVER = "jobs.example.org"
TOKEN = "test-token-" + "x" * 32  # a server needs one (JOB-89)
#: ... and a sign-in (JOB-101)
GOOGLE = {
    "jobops_google_client_id": "test.apps.googleusercontent.com",
    "jobops_google_client_secret": "test-secret",
    "jobops_secret_key": SECRET_KEY,
}


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # pyright: ignore[reportCallIssue]


def test_this_computer_is_the_default() -> None:
    s = settings()
    assert (s.jobops_app_url, s.jobops_allowed_hosts) == (LOCAL_URL, list(LOCAL_HOSTS))


def test_a_server_address_is_accepted() -> None:
    s = settings(
        jobops_app_url=f"https://{SERVER}",
        jobops_allowed_hosts=[SERVER.upper()],
        jobops_mcp_token=TOKEN,
        **GOOGLE,
    )
    assert s.jobops_allowed_hosts == [SERVER]


@pytest.mark.parametrize(
    "values",
    [
        {"jobops_app_url": f"https://{SERVER}"},  # its host is not allowed
        {"jobops_app_url": f"https://{SERVER}/jobs", "jobops_allowed_hosts": [SERVER]},
        {"jobops_app_url": f"ftp://{SERVER}", "jobops_allowed_hosts": [SERVER]},
        {"jobops_allowed_hosts": ["https://jobs.example.org"]},
        {"jobops_allowed_hosts": ["jobs.example.org:8000"]},
        {"jobops_allowed_hosts": ["*"]},
        {"jobops_allowed_hosts": []},
    ],
)
def test_a_wrong_address_stops_the_app_at_start(values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        settings(**values)


def test_the_settings_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBOPS_APP_URL", f"https://{SERVER}")
    monkeypatch.setenv("JOBOPS_ALLOWED_HOSTS", json.dumps([SERVER, "localhost"]))
    monkeypatch.setenv("JOBOPS_MCP_TOKEN", TOKEN)
    for name, value in GOOGLE.items():
        monkeypatch.setenv(name.upper(), value)
    s = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
    assert (s.jobops_app_url, s.jobops_allowed_hosts) == (
        f"https://{SERVER}",
        [SERVER, "localhost"],
    )


@pytest.fixture
def on_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("JOBOPS_APP_URL", f"https://{SERVER}")
    monkeypatch.setenv("JOBOPS_ALLOWED_HOSTS", json.dumps([SERVER]))
    monkeypatch.setenv("JOBOPS_MCP_TOKEN", TOKEN)
    for name, value in GOOGLE.items():
        monkeypatch.setenv(name.upper(), value)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_pages_answer_only_on_the_allowed_hosts(on_server: None) -> None:
    app = FastAPI()

    @app.get("/page", dependencies=[Depends(local_only)])
    def page() -> str:  # pyright: ignore[reportUnusedFunction]
        return "ok"

    assert TestClient(app, base_url=f"https://{SERVER}").get("/page").status_code == 200
    refused = TestClient(app, base_url="http://127.0.0.1").get("/page")
    assert refused.status_code == 421 and SERVER in refused.text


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


@pytest.mark.parametrize(
    ("base", "headers", "status"),
    [
        (f"https://{SERVER}", {}, 200),  # the default port: no port in the Host header
        (f"http://{SERVER}:8000", {"Origin": f"http://{SERVER}:8000"}, 200),
        (f"https://{SERVER}", {"Origin": f"https://{SERVER}"}, 200),
        (f"https://{SERVER}", {"Origin": "https://evil.example.com"}, 403),
        ("http://127.0.0.1:8000", {}, 421),  # not on the list any more
    ],
)
def test_the_mcp_server_answers_only_on_the_allowed_hosts(
    base: str, headers: dict[str, str], status: int
) -> None:
    app = http_app(create_server(make_engine(), "test-agent"), [SERVER])
    with TestClient(app, base_url=base) as client:
        response = client.post("/mcp", json=INITIALIZE, headers={**ACCEPT, **headers})
    assert response.status_code == status


def test_the_helper_gives_the_agent_the_app_address() -> None:
    server = mcp_config("test-agent", f"https://{SERVER}")["mcpServers"]
    assert server == {  # pyright: ignore[reportUnknownMemberType]
        "jobops": {
            "type": "http",
            "url": f"https://{SERVER}/mcp",
            "headers": {"X-JobOps-Agent": "test-agent"},
        }
    }
