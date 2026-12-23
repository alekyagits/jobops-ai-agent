"""The production stack and the check that keeps private files out of the image (JOB-93)."""

from __future__ import annotations

import io
import json
import re
import tarfile
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import Engine, create_engine, text

from ci.check_image_files import files_in, problems
from jobops.worker_health import MAX_AGE_S, check

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "app/.venv/lib/python3.12/site-packages/jobops"


class ComposeLoader(yaml.SafeLoader):
    """Reads compose's own tags: ``!reset`` gives None, ``!override`` gives the value."""


def _override(loader: ComposeLoader, node: yaml.Node) -> Any:
    assert isinstance(node, yaml.MappingNode)
    return loader.construct_mapping(node, deep=True)


ComposeLoader.add_constructor("!reset", lambda _loader, _node: None)  # pyright: ignore[reportUnknownMemberType, reportUnknownLambdaType, reportUnknownArgumentType]
ComposeLoader.add_constructor("!override", _override)  # pyright: ignore[reportUnknownMemberType]


def services(name: str) -> dict[str, Any]:
    text = (ROOT / name).read_text(encoding="utf-8")
    return yaml.load(text, Loader=ComposeLoader)["services"]  # noqa: S506 - a safe loader


# --- the production stack ---------------------------------------------------------


def test_a_server_runs_the_published_image_and_never_builds() -> None:
    dev, prod = services("compose.yaml"), services("compose.prod.yaml")
    assert set(prod) == set(dev), "say what each service does on a server"
    ours = [name for name, s in dev.items() if s["image"] == "jobops:dev"]
    assert sorted(ours) == ["app", "migrate", "worker"]
    assert {prod[name]["image"] for name in ours} == {
        "${JOBOPS_IMAGE:-ghcr.io/alekyagits/jobops-ai-agent:develop}"
    }
    assert [name for name, s in dev.items() if "build" in s] == ["app"]
    assert "build" in prod["app"] and prod["app"]["build"] is None


def test_everything_that_keeps_running_restarts_and_limits_its_logs() -> None:
    prod = services("compose.prod.yaml")
    for name in set(prod) - {"migrate"}:
        assert prod[name]["restart"] == "always", name
        assert {"max-size", "max-file"} <= set(prod[name]["logging"]["options"]), name


def test_a_server_opens_no_new_ports_and_mounts_no_source() -> None:
    dev, prod = services("compose.yaml"), services("compose.prod.yaml")
    assert not any("ports" in s or "volumes" in s for s in prod.values())
    mounts = [v for s in dev.values() for v in s.get("volumes", [])]
    assert mounts and not any("src" in m or m.startswith((".:", "./:")) for m in mounts)


# --- private files ----------------------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [
        "app/.env",
        "app/profiles/me.yaml",
        "app/README.md",  # nothing but the installed app belongs there
        "home/app/.env.local",
        "tmp/jobops-2026-12-23-023000.dump",
        "srv/profiles/me.yaml",
        "srv/prompts/devops.md",
        "srv/base.docx",
        "root/.ssh/id_ed25519",
        f"{PACKAGE}/data/me.yaml",  # in src/ on this computer, but not in git
    ],
)
def test_private_files_are_found(name: str) -> None:
    [found] = {line.split(":")[0] for line in problems([name], {"db/models.py"})}
    assert found == name


def test_the_installed_app_and_its_packages_are_fine() -> None:
    site = PACKAGE.removesuffix("/jobops")
    files = [
        "etc/passwd",
        f"{PACKAGE}/db/models.py",
        f"{PACKAGE}/db/__pycache__/models.cpython-312.pyc",
        f"{site}/docx/templates/default.docx",
        f"{site}/mcp/server/mcpserver/prompts/base.py",
    ]
    assert problems(files, {"db/models.py"}) == []


def test_every_layer_is_read(tmp_path: Path) -> None:
    """A file added in one layer and deleted in the next can still be downloaded."""

    def pack(files: dict[str, bytes]) -> bytes:
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w") as tar:
            for name, content in files.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
        return buffer.getvalue()

    saved = tmp_path / "image.tar"
    saved.write_bytes(
        pack(
            {
                "manifest.json": json.dumps([{"Layers": ["one", "two"]}]).encode(),
                "one": pack({"app/.env": b"SECRET=1"}),
                "two": pack({"app/.wh..env": b""}),
            }
        )
    )
    assert problems(files_in(saved), set()) == [
        "app/.env: looks private",
        "app/.env: only the installed app belongs in /app",
    ]


def test_ci_checks_the_image_before_it_is_published() -> None:
    folder = ROOT / ".github" / "workflows"
    for name in ("ci.yml", "image.yml"):
        workflow = (folder / name).read_text(encoding="utf-8")
        assert "scripts/ci/check_image_files.py" in workflow
        assert "ubuntu-24.04-arm" in workflow
    publish = (folder / "image.yml").read_text(encoding="utf-8")
    order = [publish.index(s) for s in ("check_image_files.py", "smoke_prod.sh", "docker push")]
    assert order == sorted(order)
    assert not re.search(r"^\s*pull_request", publish, re.M)  # a pull request never publishes


# --- the worker's health check ----------------------------------------------------


def test_the_worker_is_healthy_while_its_heartbeat_is_recent(engine: Engine) -> None:
    def beat(age: timedelta) -> None:
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM procrastinate_workers"))
            conn.execute(
                text("INSERT INTO procrastinate_workers (last_heartbeat) VALUES (now() - :age)"),
                {"age": age},
            )

    assert check(engine) == "no worker is running"
    beat(timedelta(seconds=10))
    assert check(engine) is None
    beat(timedelta(seconds=MAX_AGE_S + 30))
    assert check(engine) == "last heartbeat 150 s ago"


def test_a_database_that_is_down_is_unhealthy() -> None:
    down = create_engine(
        "postgresql+psycopg://x:x@127.0.0.1:1/x", connect_args={"connect_timeout": 2}
    )
    assert check(down) == "database: OperationalError"
