"""The totals for a public page: right numbers, nothing private, never in the way (JOB-153)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx2 as httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops import public_stats, worker
from jobops.bucket import Bucket
from jobops.db.models import (
    AgentScore,
    EvalResult,
    Posting,
    PostingSource,
    Prescore,
    Profile,
    Run,
    User,
)
from jobops.public_stats import RunFacts, collect, days, publish, stats_bucket
from jobops.settings import INDIA, Settings
from jobops.worker import SLOTS

SECRET = "made-up-secret"  # noqa: S105 - not a real key
FULL = {
    "jobops_stats_endpoint": "https://storage.example.com",
    "jobops_stats_bucket": "public",
    "jobops_stats_key_id": "made-up-id",
    "jobops_stats_secret_key": SECRET,
}


def at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=INDIA)


NOW = at(29, 14)
OLD = at(1, 8)


def day(runs: list[RunFacts], now: datetime = NOW, oldest: datetime | None = OLD) -> dict[str, Any]:
    """How 29 December went."""
    return days(runs, oldest, SLOTS, INDIA, now)[-1]


def ran(
    hour: int, minute: int = 0, status: str = "succeeded", trigger: str = "scheduled"
) -> RunFacts:
    return RunFacts(at(29, hour, minute), status, trigger)


# --- days -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("runs", "state", "counts"),
    [
        ([ran(8), ran(13)], "on_time", (2, 0, 0)),
        ([ran(8), ran(13, status="partial")], "on_time", (2, 0, 0)),
        ([ran(8), ran(13, 40, trigger="catch_up")], "caught_up", (1, 1, 0)),
        ([ran(8), ran(13, 50)], "caught_up", (1, 1, 0)),  # its timer slept too
        (
            [ran(8, status="failed"), ran(8, 12, trigger="catch_up"), ran(13)],
            "caught_up",
            (1, 1, 0),
        ),
        ([ran(8, status="failed"), ran(13)], "missed", (1, 0, 1)),
        ([ran(13)], "missed", (1, 0, 1)),
        ([ran(8), ran(13, status="running")], "on_time", (1, 0, 0)),  # not known yet
    ],
)
def test_how_a_day_went(runs: list[RunFacts], state: str, counts: tuple[int, int, int]) -> None:
    found = day(runs)
    assert found["state"] == state
    assert (found["on_time"], found["caught_up"], found["missed"]) == counts


def test_a_slot_is_missed_only_when_it_is_due() -> None:
    assert day([ran(8)], now=at(29, 12, 59))["missed"] == 0
    assert day([ran(8)], now=at(29, 13, 29))["missed"] == 0
    assert day([ran(8)], now=at(29, 13, 30))["missed"] == 1


def test_a_run_after_midnight_belongs_to_the_evening_before() -> None:
    late = RunFacts(at(29, 0, 30), "succeeded", "catch_up")
    found = days([late], OLD, SLOTS, INDIA, at(29, 7))
    assert found[-2]["caught_up"] == 1
    assert found[-1]["state"] == "no_data"  # nothing was due yet today


def test_the_us_slots_count_from_their_first_day() -> None:
    def count(day: int) -> dict[str, Any]:
        now = datetime(2027, 1, day, 23, tzinfo=INDIA)
        runs = [
            RunFacts(datetime(2027, 1, day, hour, minute, tzinfo=INDIA), "succeeded", "scheduled")
            for hour, minute in ((6, 30), (8, 0), (13, 0), (19, 0), (19, 30))
        ]
        return days(runs, OLD, SLOTS, INDIA, now)[-1]

    before, first, then = count(8), count(9), count(10)
    assert (before["on_time"], before["missed"]) == (3, 0)
    assert (first["on_time"], first["missed"]) == (4, 0)  # 08:00 CST is 19:30 in India
    assert (then["on_time"], then["missed"]) == (5, 1)  # nothing ran at 00:30, 13:00 CST


def test_days_before_the_first_run_have_no_data() -> None:
    found = days([ran(13)], at(29, 13), SLOTS, INDIA, NOW)
    assert len(found) == 30
    assert [d["state"] for d in found[:-1]] == ["no_data"] * 29
    assert found[-1] == {
        "date": "2026-12-29",
        "state": "on_time",
        "on_time": 1,
        "caught_up": 0,
        "missed": 0,
    }
    assert {d["state"] for d in days([], None, SLOTS, INDIA, NOW)} == {"no_data"}


# --- what is collected ------------------------------------------------------------


@pytest.fixture
def filled(engine: Engine) -> Iterator[Engine]:
    """Two owners' profiles; one run that saw three jobs, and a job somebody added by hand."""
    points = dict.fromkeys(
        ("total", "role_fit", "skills", "experience", "location", "freshness"), 5
    )
    with Session(engine) as s:
        owner = s.scalars(select(User).where(User.name == "owner")).one()
        other = User(name="bela")
        s.add(other)
        s.flush()
        mine = Profile(slug="mine", user_id=owner.id, **profile_fields())
        theirs = Profile(slug="theirs", user_id=other.id, **profile_fields())
        run = Run(
            trigger="scheduled",
            status="partial",
            started_at=at(29, 13),
            finished_at=at(29, 13, 3),
            counts={
                "lever": {"fetched": 70, "outside": 60, "new": 2, "errors": 0},
                "ashby": {"fetched": 30, "outside": 25, "new": 1, "errors": 1},
            },
        )
        s.add_all([mine, theirs, run])
        s.flush()
        for n in range(4):
            job = Posting(
                fingerprint=f"f{n}",
                company_name="Secret Company",
                title="Secret title",
                apply_url="https://jobs.example.com/secret",
            )
            s.add(job)
            s.flush()
            by_hand = n == 3
            listings = ["manual"] if by_hand else ["lever", "ashby"][: 1 + (n == 0)]
            for source in listings:
                s.add(
                    PostingSource(
                        posting_id=job.id,
                        source=source,
                        external_id=f"{source}-{n}",
                        url="https://jobs.example.com/secret",
                        last_run_id=run.id,
                        added_by=owner.id if by_hand else None,
                    )
                )
            s.add(
                Prescore(
                    posting_id=job.id,
                    profile_id=mine.id,
                    rules_version=1,
                    inputs_sha256="x",
                    **points,
                )
            )
            s.add(
                AgentScore(
                    posting_id=job.id,
                    profile_id=mine.id if n == 0 else theirs.id,
                    why="Secret reason",
                    agent="a",
                    model="m",
                    inputs_sha256="x",
                    **points,
                )
            )
        for profile, labelled, precision, when in (
            (mine, 48, 0.8, at(28, 13)),
            (mine, 50, 0.9, at(29, 13)),
            (theirs, 400, 0.1, at(29, 13)),
        ):
            s.add(
                EvalResult(
                    profile_id=profile.id,
                    labelled=labelled,
                    good=1,
                    maybe=0,
                    bad=0,
                    precision_at_10=precision,
                    good_in_bottom_half=0,
                    rules_version=1,
                    weights={},
                    evaluated_at=when,
                )
            )
        s.commit()
        other_id = other.id
    yield engine
    with Session(engine) as s:
        s.execute(delete(Posting))
        s.execute(delete(Run))
        s.execute(delete(Profile))
        s.execute(delete(User).where(User.id == other_id))
        s.commit()


def profile_fields() -> dict[str, Any]:
    needed = {
        c.name
        for c in Profile.__table__.columns
        if not c.nullable and c.default is None and c.server_default is None
    } - {"id", "slug", "user_id"}
    values: dict[str, Any] = {"name": "Secret Name", "source_sha256": "x"}
    kinds = {c.name: c.type.python_type for c in Profile.__table__.columns if c.name in needed}
    return {name: values.get(name, kind()) for name, kind in kinds.items()}


def test_the_numbers_of_the_latest_run(filled: Engine) -> None:
    found = collect(filled, Settings(), SLOTS, NOW)
    assert found["latest_run"] == {
        "started_at": "2026-12-29T07:30:00Z",
        "finished_at": "2026-12-29T07:33:00Z",
        "seconds": 180,
        "status": "partial",
        "fetched": 100,
        "in_area": 15,
        "jobs": 3,  # one is on two boards, and the one added by hand is not the run's
        "new": 3,
        "rule_scored": 3,
        "ai_scored": 1,  # not those of another person
    }
    assert found["last_good_run_at"] == "2026-12-29T07:33:00Z"
    assert found["sources"] == {"on": 2, "healthy": 1}
    assert found["ranking"] == {
        "precision_at_10": 0.9,
        "rated_jobs": 50,
        "measured_at": "2026-12-29T07:30:00Z",
    }


def test_nothing_private_is_published(filled: Engine) -> None:
    """A new field has to be added here too, which is the moment to ask if it may be public."""
    found = collect(filled, Settings(), SLOTS, NOW)
    text = json.dumps(found)
    for private in ("Secret", "example.com", "owner", "bela", "mine", "theirs", "lever"):
        assert private not in text
    assert set(found) == {
        "version",
        "published_at",
        "schedule",
        "last_good_run_at",
        "latest_run",
        "sources",
        "ranking",
        "days",
    }
    assert found["schedule"] == {
        "timezone": "Asia/Kolkata",
        "slots": ["00:30", "06:30", "08:00", "13:00", "19:00", "19:30"],  # with the US ones
    }


def test_before_the_first_run_there_is_little_to_say(engine: Engine) -> None:
    found = collect(engine, Settings(), SLOTS, NOW)
    assert (found["latest_run"], found["ranking"], found["last_good_run_at"]) == (None,) * 3
    assert found["sources"] == {"on": 0, "healthy": 0}


# --- publishing -------------------------------------------------------------------


def test_publish_uploads_the_file(engine: Engine) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request.read()
        seen.append(request)
        return httpx.Response(200)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    bucket = Bucket("https://storage.example.com", "public", "made-up-id", SECRET, client=client)
    assert publish(engine, SLOTS, NOW, bucket) is True
    [request] = seen
    assert (request.method, request.url.path) == ("PUT", "/public/jobops-stats.json")
    assert request.headers["content-type"] == "application/json"
    assert request.headers["content-length"] == str(len(request.content))
    assert json.loads(request.content)["published_at"] == "2026-12-29T08:30:00Z"


def test_a_failed_upload_is_only_logged(engine: Engine, caplog: pytest.LogCaptureFixture) -> None:
    client = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(403)))
    bucket = Bucket("https://storage.example.com", "public", "made-up-id", SECRET, client=client)
    assert publish(engine, SLOTS, NOW, bucket) is False
    assert "were not published" in caplog.text
    assert SECRET not in caplog.text


def test_it_is_off_by_default(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(public_stats, "collect", None)
    assert stats_bucket(Settings()) is None
    assert publish(engine, SLOTS) is False


@pytest.mark.parametrize("name", list(FULL))
def test_half_set_settings_are_refused(name: str) -> None:
    rest = {k: v for k, v in FULL.items() if k != name}
    with pytest.raises(ValidationError, match=f"also needs {name.upper()}"):
        Settings(**rest)  # pyright: ignore[reportArgumentType]


def test_the_backup_bucket_is_never_the_public_one() -> None:
    backup = {k.replace("stats", "backup"): v for k, v in FULL.items()}
    with pytest.raises(ValidationError, match="is the backup bucket"):
        Settings(**FULL | backup)  # pyright: ignore[reportArgumentType]
    found = stats_bucket(Settings(**FULL))  # pyright: ignore[reportArgumentType]
    assert found and found.name == "public"


@pytest.mark.anyio
@pytest.mark.parametrize("anyio_backend", ["asyncio"])
async def test_every_run_publishes_also_a_failed_one(monkeypatch: pytest.MonkeyPatch) -> None:
    published: list[object] = []

    async def works(_engine: object, trigger: str) -> tuple[int, None]:
        return 7, None

    async def breaks(_engine: object, trigger: str) -> tuple[int, None]:
        raise RuntimeError("the run broke")

    def publishes(*args: object) -> None:
        published.append(args)

    monkeypatch.setattr(worker, "engine", lambda: "engine")
    monkeypatch.setattr(public_stats, "publish", publishes)
    monkeypatch.setattr(worker, "run_pipeline", works)
    assert await worker.run_and_publish("scheduled") == 7
    monkeypatch.setattr(worker, "run_pipeline", breaks)
    with pytest.raises(RuntimeError, match="the run broke"):
        await worker.run_and_publish("catch_up")
    assert published == [("engine", SLOTS)] * 2


def test_late_by_more_than_a_quarter_of_an_hour() -> None:
    start = at(29, 8)
    for late, state in ((timedelta(minutes=15), "on_time"), (timedelta(minutes=16), "caught_up")):
        run = RunFacts((start + late).astimezone(UTC), "succeeded", "scheduled")
        assert day([run], now=at(29, 12))["state"] == state
