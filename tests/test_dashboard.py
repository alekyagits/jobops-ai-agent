"""The Grafana dashboard (JOB-55): provisioned from the repo, and only with real metrics."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from opentelemetry.metrics import CallbackOptions
from sqlalchemy import Engine, create_engine, delete
from sqlalchemy.orm import Session

from jobops.db.models import Run
from jobops.ingest import last_success_callback
from jobops.regions import REGIONS

ROOT = Path(__file__).parents[1]
DASHBOARD: dict[str, Any] = json.loads(
    (ROOT / "grafana" / "dashboards" / "jobops.json").read_text(encoding="utf-8")
)
#: What Prometheus adds to the name of a counter, a unit in seconds and a histogram.
SUFFIX = re.compile(r"(_seconds)?(_total|_count|_sum|_bucket)?$")


def reported_metrics() -> set[str]:
    """Metrics the code creates, as Prometheus spells them, without suffixes."""
    created = re.compile(r'\bcreate_\w+\(\s*"(jobops\.[\w.]+)"')
    code = "\n".join(p.read_text(encoding="utf-8") for p in (ROOT / "src").rglob("*.py"))
    return {name.replace(".", "_") for name in created.findall(code)}


@pytest.mark.parametrize(
    "path",
    [
        "grafana/dashboards/jobops.json",
        "docs/runbooks/telemetry.md",
        "grafana/provisioning/alerts.yaml",
    ],
)
def test_only_metrics_that_exist_are_used(path: str) -> None:
    text = (ROOT / path).read_text(encoding="utf-8")
    used = {SUFFIX.sub("", name) for name in re.findall(r"\bjobops_[a-z_]+", text)}
    assert len(used) > 2
    assert used <= reported_metrics()


def test_the_panels_the_pipeline_needs_are_there() -> None:
    titles = [p["title"] for p in DASHBOARD["panels"]]
    assert len(titles) == len(set(titles))
    assert {
        "Last runs", "Fetched per source", "Errors per source", "Scoring backlog",
        "MCP errors per tool",
    } <= set(titles)  # fmt: skip
    for panel in DASHBOARD["panels"]:
        assert panel["description"]
        if panel["type"] != "alertlist":  # these uids are fixed in the image
            assert panel["datasource"]["uid"] in ("prometheus", "tempo", "loki")


def test_the_source_panels_can_be_split_by_region() -> None:
    choice = next(v for v in DASHBOARD["templating"]["list"] if v["name"] == "region")
    offered = {part.rpartition(" : ")[2] for part in choice["query"].split(", ")}
    assert offered == {*REGIONS, "several", "other"}
    split = {p["title"] for p in DASHBOARD["panels"] if "$region" in json.dumps(p)}
    assert split == {"Fetched per source", "New per source"}
    places = [tuple(p["gridPos"][k] for k in "xywh") for p in DASHBOARD["panels"]]
    for n, (x, y, w, h) in enumerate(places):  # no panel covers another
        for x2, y2, w2, h2 in places[n + 1 :]:
            assert x + w <= x2 or x2 + w2 <= x or y + h <= y2 or y2 + h2 <= y


def test_compose_loads_the_dashboard() -> None:
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    lgtm = compose["services"]["lgtm"]
    mounts = dict(v.removesuffix(":ro").rsplit(":", 1) for v in lgtm["volumes"])
    provider = yaml.safe_load(
        (ROOT / "grafana" / "provisioning" / "jobops.yaml").read_text(encoding="utf-8")
    )["providers"][0]
    target = provider["options"]["path"]
    assert mounts["./grafana/dashboards"] == target
    assert mounts["./grafana/provisioning/jobops.yaml"].endswith("/dashboards/jobops.yaml")
    home = lgtm["environment"]["GF_DASHBOARDS_DEFAULT_HOME_DASHBOARD_PATH"]
    assert home == f"{target}/jobops.json"


def test_the_last_good_run_is_reported(engine: Engine) -> None:
    now = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)

    def read() -> list[float]:
        return [o.value for o in last_success_callback(engine)(CallbackOptions())]

    with Session(engine) as s:
        s.execute(delete(Run))
        s.commit()
        assert read() == []
        for hours, status in ((5, "succeeded"), (3, "partial"), (1, "failed")):
            s.add(Run(trigger="scheduled", status=status, finished_at=now - timedelta(hours=hours)))
        s.add(Run(trigger="scheduled", status="running"))
        s.commit()
        assert read() == [(now - timedelta(hours=3)).timestamp()]
        s.execute(delete(Run))
        s.commit()


def test_a_database_that_is_down_gives_no_value() -> None:
    down = create_engine(
        "postgresql+psycopg://x:x@127.0.0.1:1/x", connect_args={"connect_timeout": 2}
    )
    assert list(last_success_callback(down)(CallbackOptions())) == []
