"""Source health from the stored runs, and the Grafana alert rules (JOB-56)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from opentelemetry.metrics import CallbackOptions
from sqlalchemy import Engine, create_engine, delete
from sqlalchemy.orm import Session

from jobops.db.models import Run
from jobops.source_health import RUNS, SourceHealth, health_callback, source_health
from jobops.sources.base import CompanyTarget, ContractError, collect_source
from jobops.sources.http import PoliteClient
from jobops.sources.keka import KekaAdapter

ROOT = Path(__file__).parents[1]
NOW = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
ALERTS: dict[str, Any] = yaml.safe_load(
    (ROOT / "grafana" / "provisioning" / "alerts.yaml").read_text(encoding="utf-8")
)
RULES: list[dict[str, Any]] = ALERTS["groups"][0]["rules"]


@pytest.fixture
def runs(engine: Engine) -> Iterator[Engine]:
    with Session(engine) as s:
        s.execute(delete(Run))
        s.commit()
    yield engine
    with Session(engine) as s:
        s.execute(delete(Run))
        s.commit()


def add(engine: Engine, *counts: dict[str, tuple[int, int]], done: bool = True) -> None:
    """Runs, oldest first, as source -> (errors, changed)."""
    with Session(engine) as s:
        for run in counts:
            stored = {name: {"errors": e, "changed": c} for name, (e, c) in run.items()}
            s.add(Run(status="partial", counts=stored, finished_at=NOW if done else None))
            s.flush()  # ids in this order
        s.commit()


def test_no_runs_report_nothing(runs: Engine) -> None:
    assert source_health(runs) == {}


def test_only_the_latest_failures_in_a_row_count(runs: Engine) -> None:
    add(
        runs,
        {"keka": (1, 0), "lever": (1, 0)},
        {"keka": (0, 0), "lever": (2, 0)},
        {"keka": (1, 0), "lever": (1, 0)},
    )
    assert source_health(runs) == {"keka": SourceHealth(1), "lever": SourceHealth(3)}


def test_runs_that_say_nothing_about_a_source_are_skipped(runs: Engine) -> None:
    add(runs, {"keka": (2, 2)}, {"keka": (1, 1)}, {"lever": (0, 0)}, {})
    add(runs, {"keka": (0, 0)}, done=False)  # still going
    assert source_health(runs)["keka"] == SourceHealth(failed_runs=2, changed_boards=1)


def test_a_clean_run_clears_both(runs: Engine) -> None:
    add(runs, {"keka": (3, 3)}, {"keka": (0, 0)})
    assert source_health(runs)["keka"] == SourceHealth()


def test_sources_that_are_off_or_removed_are_left_out(runs: Engine) -> None:
    add(runs, {"adzuna": (1, 0), "gone": (1, 0)})
    assert source_health(runs) == {}


def test_runs_from_before_the_count_existed(runs: Engine) -> None:
    with Session(runs) as s:
        s.add(Run(status="partial", counts={"keka": {"errors": 1}}, finished_at=NOW))
        s.commit()
    assert source_health(runs)["keka"] == SourceHealth(failed_runs=1)


def test_the_look_back_is_limited(runs: Engine) -> None:
    add(runs, *[{"keka": (1, 0)}] * (RUNS + 3))
    assert source_health(runs)["keka"].failed_runs == RUNS


def test_metrics_per_source(runs: Engine) -> None:
    add(runs, {"keka": (2, 1), "lever": (0, 0)})
    seen = health_callback(runs, lambda h: h.changed_boards)(CallbackOptions())
    assert {o.attributes["source"]: o.value for o in seen if o.attributes} == {
        "keka": 1,
        "lever": 0,
    }


def test_a_database_that_is_down_gives_no_value() -> None:
    down = create_engine(
        "postgresql+psycopg://x:x@127.0.0.1:1/x", connect_args={"connect_timeout": 2}
    )
    assert list(health_callback(down, lambda h: h.failed_runs)(CallbackOptions())) == []


class ChangedKeka(KekaAdapter):
    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[Any]:
        if company.name == "Changed":
            raise ContractError("publishedOn: Field required")
        raise RuntimeError("something else")


@pytest.mark.anyio
async def test_a_contract_failure_is_counted_apart() -> None:
    companies = [CompanyTarget(name=n, board_slug=n.lower()) for n in ("Changed", "Broken")]
    async with PoliteClient() as client:
        result = await collect_source(ChangedKeka(), client, companies)
    assert (result.counts["errors"], result.counts["changed"]) == (2, 1)


# --- the rules --------------------------------------------------------------------------


def test_there_is_a_rule_for_each_risk() -> None:
    queries = " ".join(r["data"][0]["model"]["expr"] for r in RULES)
    for metric in ("source_failed_runs", "source_changed_boards", "score_backlog"):
        assert f"jobops_{metric}" in queries


@pytest.mark.parametrize("rule", RULES, ids=lambda r: r["uid"])
def test_each_rule_links_to_a_runbook_and_a_panel(rule: dict[str, Any]) -> None:
    url: str = rule["annotations"]["runbook_url"]
    name = url.rpartition("/docs/runbooks/")[2]
    text = (ROOT / "docs" / "runbooks" / name).read_text(encoding="utf-8")
    assert f"**{rule['title']}**" in text  # the runbook names its alert
    dashboard = json.loads(
        (ROOT / "grafana" / "dashboards" / "jobops.json").read_text(encoding="utf-8")
    )
    assert rule["annotations"]["__dashboardUid__"] == dashboard["uid"]
    assert rule["annotations"]["__panelId__"] in {str(p["id"]) for p in dashboard["panels"]}
    query: str = rule["data"][0]["model"]["expr"]
    assert query.count("jobops_") == query.count('{job="jobops"')  # not trial data
    assert rule["noDataState"] == "OK"  # the computer may be off


def test_compose_loads_the_rules() -> None:
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text(encoding="utf-8"))
    mounts: list[str] = compose["services"]["lgtm"]["volumes"]
    assert any(
        m.startswith("./grafana/provisioning/alerts.yaml:") and "/provisioning/alerting/" in m
        for m in mounts
    )
