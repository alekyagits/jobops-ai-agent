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
WINTER = "2026-12-22T00:00:00+00:00"

#: Runs in its own process, because the server's zone and the schedule are read at start.
#: It asks Procrastinate's own iterator for the next runs after START.
SCRIPT = """
import json, os, time
from datetime import UTC, datetime
from jobops import worker

start = datetime.fromisoformat(os.environ["START"])
def after(name, n):
    fires = []
    for task in worker.app.periodic_registry.periodic_tasks.values():
        at = start.timestamp()
        for _ in range(n if task.task.name == name else 0):
            at = task.croniter.get_next(ret_type=float, start_time=at)
            fires.append(at)
    return [datetime.fromtimestamp(at, UTC).strftime("%d %H:%M") for at in sorted(fires)[:n]]

print(json.dumps({
    "server_offset": time.localtime(start.timestamp()).tm_gmtoff,
    "ingest": after("ingest.scheduled", 7),
    "cleanup": after("retention.purge", 1),
    "last_slot": worker.last_slot(start).isoformat(),
}))
"""


def schedule(server_zone: str, **env: str) -> dict[str, Any]:
    done = subprocess.run(  # noqa: S603 - our own script
        [sys.executable, "-c", SCRIPT],
        cwd=ROOT,
        env={
            **os.environ,
            "TZ": server_zone,
            "JOBOPS_TIMEZONE": "Asia/Kolkata",
            "START": WINTER,
            **env,
        },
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
        # India (5:30 ahead of UTC) at 02:30, 07:30 and 13:30; US Central (6 behind) at 01:00,
        # 14:00 and 19:00
        "ingest": [
            "22 01:00",
            "22 02:30",
            "22 07:30",
            "22 13:30",
            "22 14:00",
            "22 19:00",
            "23 01:00",
        ],
        "cleanup": ["22 21:30"],  # 03:00 on the 23rd
        "last_slot": "2026-12-21T13:00:00-06:00",
    }


def test_the_us_runs_follow_daylight_saving() -> None:
    found = schedule("UTC0", START="2027-07-01T00:30:00+00:00")
    # US Central is 5 behind UTC in summer: its runs are an hour earlier, those of India are not
    assert found["ingest"][:6] == [
        "01 02:30",
        "01 07:30",
        "01 13:00",
        "01 13:30",
        "01 18:00",
        "02 00:00",
    ]
    assert found["last_slot"] == "2027-06-30T19:00:00-05:00"


def test_us_central_as_the_time_zone_gives_three_runs() -> None:
    found = schedule("UTC0", JOBOPS_TIMEZONE="America/Chicago")
    assert found["ingest"][:4] == ["22 01:00", "22 14:00", "22 19:00", "23 01:00"]


def test_another_time_zone_moves_the_schedule() -> None:
    found = schedule("UTC0", JOBOPS_TIMEZONE="America/New_York")
    # The start is 19:00 in New York: that slot is the last one, and 08:00 there is next
    assert found["last_slot"] == "2026-12-21T19:00:00-05:00"
    assert found["ingest"][:4] == ["22 01:00", "22 13:00", "22 14:00", "22 18:00"]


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
