"""The schedule keeps its own time zone, whatever the server's clock says (JOB-91)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from jobops.settings import Settings, get_settings
from jobops.web.tracker import day

ROOT = Path(__file__).resolve().parents[1]

#: Runs in its own process, because the server's zone and the schedule are read at start.
#: It asks Procrastinate's own iterator for the next runs after 2026-12-22 00:00 UTC.
SCRIPT = """
import json, time
from datetime import UTC, datetime
from jobops import worker

start = datetime(2026, 12, 22, tzinfo=UTC)
def after(name, n):
    tasks = worker.app.periodic_registry.periodic_tasks.values()
    [task] = [t for t in tasks if t.task.name == name]
    runs, at = task.croniter, start.timestamp()
    fires = []
    for _ in range(n):
        at = runs.get_next(ret_type=float, start_time=at)
        fires.append(datetime.fromtimestamp(at, UTC).strftime("%d %H:%M"))
    return fires

print(json.dumps({
    "server_offset": time.localtime(start.timestamp()).tm_gmtoff,
    "ingest": after("ingest.scheduled", 4),
    "cleanup": after("retention.purge", 1),
    "last_slot": worker.last_slot(start).isoformat(),
}))
"""


def schedule(server_zone: str, **env: str) -> dict[str, Any]:
    done = subprocess.run(  # noqa: S603 - our own script
        [sys.executable, "-c", SCRIPT],
        cwd=ROOT,
        env={**os.environ, "TZ": server_zone, "JOBOPS_TIMEZONE": "Asia/Kolkata", **env},
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@pytest.mark.parametrize(("server_zone", "offset"), [("UTC0", 0), ("EST5", -5 * 3600)])
def test_runs_are_on_india_time_whatever_the_server_clock(server_zone: str, offset: int) -> None:
    found = schedule(server_zone)
    assert found == {
        "server_offset": offset,  # the server really was in another zone
        # 08:00, 13:00, 19:00 and 08:00 in India, which is 5:30 ahead of UTC
        "ingest": ["22 02:30", "22 07:30", "22 13:30", "23 02:30"],
        "cleanup": ["22 21:30"],  # 03:00 on the 23rd
        "last_slot": "2026-12-21T19:00:00+05:30",
    }


def test_another_time_zone_moves_the_schedule() -> None:
    found = schedule("UTC0", JOBOPS_TIMEZONE="America/New_York")
    # The start is 19:00 in New York: that slot is the last one, and 08:00 there is next
    assert found["last_slot"] == "2026-12-21T19:00:00-05:00"
    assert found["ingest"] == ["22 13:00", "22 18:00", "23 00:00", "23 13:00"]


def test_india_is_the_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("JOBOPS_TIMEZONE", raising=False)
    s = Settings(_env_file=None)  # pyright: ignore[reportCallIssue]
    assert s.jobops_timezone == ZoneInfo("Asia/Kolkata")


@pytest.mark.parametrize("name", ["India", "UTC+5:30", "", "../etc/passwd"])
def test_an_unknown_time_zone_stops_the_app_at_start(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JOBOPS_TIMEZONE", name)
    with pytest.raises(ValidationError, match="jobops_timezone"):
        Settings(_env_file=None)  # pyright: ignore[reportCallIssue]


def test_dates_on_the_pages_follow_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    late = datetime(2026, 12, 22, 20, 0, tzinfo=UTC)  # 01:30 the next day in India
    try:
        for zone, shown in (("Asia/Kolkata", "23 Dec 2026"), ("UTC", "22 Dec 2026")):
            monkeypatch.setenv("JOBOPS_TIMEZONE", zone)
            get_settings.cache_clear()
            assert day(late) == shown
    finally:
        get_settings.cache_clear()


def test_compose_passes_the_time_zone_to_the_app_and_the_worker() -> None:
    compose = (ROOT / "compose.yaml").read_text(encoding="utf-8")
    assert compose.count("JOBOPS_TIMEZONE: ${JOBOPS_TIMEZONE:-Asia/Kolkata}") == 2
