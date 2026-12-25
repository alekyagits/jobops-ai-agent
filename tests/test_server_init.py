"""The server's first-boot file (JOB-94). A mistake here shows only on a new server."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

INIT = Path(__file__).parents[1] / "deploy" / "server-init.yaml"


def files() -> dict[str, dict[str, Any]]:
    config: dict[str, Any] = yaml.safe_load(INIT.read_text("utf-8"))
    return {f["path"]: f for f in config["write_files"]}


def test_cloud_init_will_read_it() -> None:
    raw = INIT.read_bytes()
    assert raw.startswith(b"#cloud-config\n")  # anything else and it is silently ignored
    assert len(raw) < 16_000  # well inside what a server accepts, also once encoded


def test_what_runs_is_written_and_executable() -> None:
    config: dict[str, Any] = yaml.safe_load(INIT.read_text("utf-8"))
    for command in config["runcmd"]:
        assert files()[command[0]]["permissions"] == "0755"
        assert files()[command[0]]["content"].startswith("#!/bin/bash\n")


def test_only_a_key_opens_the_door() -> None:
    ssh = files()["/etc/ssh/sshd_config.d/10-jobops.conf"]["content"].splitlines()
    assert {
        "PasswordAuthentication no",
        "KbdInteractiveAuthentication no",
        "PermitRootLogin no",
    } <= set(ssh)
