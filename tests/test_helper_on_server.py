"""The tailor helper as a service on a server (JOB-146)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parent.parent
TOOLS = "mcp__jobops__get_role_tailoring_task,mcp__jobops__submit_role_tailored_output"
HELPERS = ("helper-owner", "helper-usa")


def services() -> dict[str, Any]:
    text = (ROOT / "compose.helper.yaml").read_text(encoding="utf-8")
    return yaml.safe_load(text)["services"]


@pytest.mark.parametrize("name", HELPERS)
def test_the_agent_gets_only_its_two_tools(name: str) -> None:
    command = services()[name]["environment"]["JOBOPS_TAILOR_COMMAND"]
    words = json.loads(re.sub(r"\$\{\w+:-(\w+)\}", r"\1", command))
    assert words[words.index("--tools") + 1] == ""
    assert words[words.index("--allowedTools") + 1] == TOOLS
    assert "--strict-mcp-config" in words and "{mcp}" in words


@pytest.mark.parametrize("name", HELPERS)
def test_a_helper_can_do_little_on_the_server(name: str) -> None:
    service = services()[name]
    assert service["user"] == "10002:10002"
    assert service["read_only"] and service["cap_drop"] == ["ALL"]
    assert service["security_opt"] == ["no-new-privileges:true"]
    assert all(volume.endswith(":ro") for volume in service["volumes"])
    assert service["restart"] == "always"


def test_each_helper_works_for_its_own_account() -> None:
    owner, usa = (services()[name] for name in HELPERS)
    assert "--key-file" not in owner["command"]
    assert usa["command"][-2:] == ["--key-file", "/etc/jobops-helper/key-usa"]
    assert "JOBOPS_MCP_TOKEN" not in usa["environment"]  # it opens the owner's data


def test_grafana_shows_which_helper_wrote_a_line() -> None:
    names = [services()[name]["environment"]["OTEL_SERVICE_NAME"] for name in HELPERS]
    assert names == ["jobops-helper-owner", "jobops-helper-usa"]
    dashboard = json.loads((ROOT / "grafana/dashboards/jobops.json").read_text(encoding="utf-8"))
    logs = [t["expr"] for p in dashboard["panels"] for t in p.get("targets", []) if "expr" in t]
    pattern = next(m[1] for e in logs if (m := re.search(r'service_name=~"([^"]+)"', e)))
    assert all(re.fullmatch(pattern, name) for name in names)


def test_the_token_is_in_no_setting() -> None:
    for service in services().values():
        tokens = {name for name in service["environment"] if "TOKEN" in name}
        assert tokens <= {"JOBOPS_MCP_TOKEN"}
    for file in ("compose.yaml", "compose.prod.yaml"):
        assert "jobops-helper" not in (ROOT / file).read_text(encoding="utf-8")


def test_the_script_and_the_services_agree() -> None:
    script = (ROOT / "scripts/server/helper.sh").read_text(encoding="utf-8")
    assert re.search(r"^ID=10002\b", script, re.M)
    assert re.search(r"^DIR=/etc/jobops-helper$", script, re.M)
    assert re.search(r"^VERSION=\d+\.\d+\.\d+$", script, re.M)
    assert len(re.findall(r"^SHA256_\w+=[0-9a-f]{64}$", script, re.M)) == 2
