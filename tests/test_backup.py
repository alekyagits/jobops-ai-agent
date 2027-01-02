"""Backups are complete, kept for 14 days, and never restored over existing data (JOB-92)."""

from __future__ import annotations

import subprocess
import uuid
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import Engine, create_engine, delete, select, text, update
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from jobops import backup, backup_alert
from jobops.backup import BackupError, back_up, fetch, main, restore, show, too_old
from jobops.backup_alert import check_backups, record
from jobops.bucket import BucketError
from jobops.db.models import BackupRun, Company, User
from jobops.outbox import Mail
from jobops.settings import get_settings

NOW = datetime(2026, 12, 23, 2, 30)
NAME = "jobops-2026-12-23-023000.dump"


class FakeBucket:
    """The four calls of a bucket, in memory."""

    name = "backups"

    def __init__(self, files: dict[str, bytes] | None = None, *, broken: bool = False) -> None:
        self.files = files or {}
        self.broken = broken

    def upload(self, path: Path, key: str) -> None:
        if self.broken:
            raise BucketError("PUT /backups: 403 AccessDenied")
        self.files[key] = path.read_bytes()

    def download(self, key: str, path: Path) -> None:
        path.write_bytes(self.files[key])

    def names(self, prefix: str) -> list[str]:
        return sorted(n for n in self.files if n.startswith(prefix))

    def delete(self, key: str) -> None:
        del self.files[key]


@pytest.fixture
def fake_tools(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Postgres tools that write a made-up dump; returns the tools that ran."""
    ran: list[str] = []

    def run(args: Sequence[str], *, source: Path | None = None, target: Path | None = None) -> str:
        ran.append(args[0])
        if target:
            target.write_bytes(b"dump")
        return "1; 0 1 TABLE DATA public posting jobops" if "--list" in args else ""

    monkeypatch.setattr(backup, "run_tool", run)
    return ran


@pytest.fixture
def url(engine: Engine) -> URL:
    return engine.url


@pytest.fixture
def spare(db_url: str) -> Iterator[URL]:
    """The address of a database that does not exist yet; dropped afterwards."""
    url = make_url(db_url).set(database=f"jobops_test_{uuid.uuid4().hex[:8]}")
    yield url
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
    admin.dispose()


def names(*days: int, month: int = 12) -> list[str]:
    return [f"jobops-2026-{month}-{day:02}-023000.dump" for day in days]


# --- which copies are kept --------------------------------------------------------


def test_the_last_days_with_a_backup_are_kept() -> None:
    nightly = names(*range(1, 17))
    assert too_old(nightly, 14) == names(1, 2)
    assert too_old(nightly[:14], 14) == []
    # A computer that was off for weeks keeps its older backups
    assert too_old(names(3, 9, month=10) + names(20), 14) == []


def test_many_backups_on_one_day_do_not_push_out_older_days() -> None:
    today = [f"jobops-2026-12-20-{hour}0000.dump" for hour in range(10, 24)]
    assert too_old(names(1, 2) + today, 2) == names(1)


def test_other_files_are_never_deleted() -> None:
    others = ["notes.txt", "jobops.dump", "jobops-2020-01-01.dump", "jobops-before-move.dump"]
    assert too_old(others + names(1, 2), 1) == names(1)


# --- making one -------------------------------------------------------------------


def test_a_backup_is_checked_uploaded_and_old_copies_go(
    url: URL, tmp_path: Path, fake_tools: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / "backups"
    folder.mkdir()
    (folder / names(1)[0]).write_bytes(b"old")
    bucket = FakeBucket({names(2)[0]: b"old", "keep.txt": b""})

    back_up(url, folder, bucket, 1, NOW)  # pyright: ignore[reportArgumentType]

    assert [p.name for p in folder.iterdir()] == [NAME]
    assert bucket.files == {NAME: b"dump", "keep.txt": b""}
    assert fake_tools == ["pg_dump", "pg_restore"]  # the second one only reads the list
    out = capsys.readouterr().out
    assert "posting 0, " in out and "uploaded to the bucket backups" in out


def test_a_failed_upload_deletes_nothing(url: URL, tmp_path: Path, fake_tools: list[str]) -> None:
    (tmp_path / names(1)[0]).write_bytes(b"old")
    with pytest.raises(BucketError):
        back_up(url, tmp_path, FakeBucket(broken=True), 1, NOW)  # pyright: ignore[reportArgumentType]
    assert sorted(p.name for p in tmp_path.iterdir()) == [names(1)[0], NAME]


def test_a_failed_dump_leaves_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def half(_args: Sequence[str], *, target: Path | None = None, **_: object) -> str:
        assert target
        target.write_bytes(b"half")
        raise BackupError("pg_dump failed: disk full")

    url = make_url("postgresql+psycopg://me@db/jobops")
    monkeypatch.setattr(backup, "run_tool", half)
    with pytest.raises(BackupError, match="disk full"):
        backup.create(url, tmp_path, NOW)
    monkeypatch.setattr(backup, "run_tool", lambda *_a, **_k: "")  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    (tmp_path / f"{NAME}.part").write_bytes(b"")
    with pytest.raises(BackupError, match="no table data"):
        backup.create(url, tmp_path, NOW)
    assert list(tmp_path.iterdir()) == []


def test_tool_errors_are_passed_on(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*_a: object, **_k: object) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess([], 1, b"", b"service db is not running\n")

    monkeypatch.setattr(subprocess, "run", fail)
    with pytest.raises(BackupError, match="pg_dump failed: service db is not running"):
        backup.run_tool(["pg_dump"])

    def missing(*_a: object, **_k: object) -> None:
        raise FileNotFoundError

    monkeypatch.setattr(subprocess, "run", missing)
    with pytest.raises(BackupError, match="docker is not installed"):
        backup.run_tool(["pg_dump"])


# --- restoring --------------------------------------------------------------------


def test_a_database_with_tables_is_never_restored_over(
    url: URL, tmp_path: Path, fake_tools: list[str]
) -> None:
    with pytest.raises(BackupError, match="is not empty"):
        restore(tmp_path / NAME, url)
    assert fake_tools == []


def test_a_missing_database_is_created_and_an_empty_one_is_used(
    spare: URL, tmp_path: Path, fake_tools: list[str]
) -> None:
    assert restore(tmp_path / NAME, spare) == {}
    assert restore(tmp_path / NAME, spare) == {}  # exists now, still empty
    assert fake_tools == ["pg_restore", "pg_restore"]


def test_a_backup_restores_with_the_same_rows(engine: Engine, spare: URL, tmp_path: Path) -> None:
    """The real thing, where the tests use the local stack's database (not in CI)."""
    try:
        backup.run_tool(["pg_isready"])
    except BackupError as err:
        pytest.skip(f"needs the db container (run `make up`): {err}")
    with Session(engine) as s:
        s.add(Company(name="Ünïcode Corp", ats="lever", board_slug="u", careers_url="https://x"))
        s.commit()
    before = backup.table_counts(engine)
    assert before["company"] == 1
    assert restore(backup.create(engine.url, tmp_path, NOW), spare) == before
    restored = create_engine(spare)
    with restored.connect() as conn:
        assert conn.scalar(text("SELECT name FROM company")) == "Ünïcode Corp"
    restored.dispose()


def test_a_backup_is_found_here_first_then_in_the_bucket(tmp_path: Path) -> None:
    folder = tmp_path / "backups"
    bucket = FakeBucket({NAME: b"dump"})
    assert fetch(NAME, folder, bucket) == folder / NAME  # pyright: ignore[reportArgumentType]
    bucket.files.clear()
    assert fetch(NAME, folder, bucket) == folder / NAME  # pyright: ignore[reportArgumentType]
    for missing in (names(1)[0], "../secrets"):
        with pytest.raises(BackupError, match="make backups lists them"):
            fetch(missing, folder, bucket)  # pyright: ignore[reportArgumentType]


def test_the_list_says_where_each_backup_is(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    show(tmp_path / "none", None)
    assert "no backups yet" in capsys.readouterr().out
    (tmp_path / NAME).touch()
    show(tmp_path, FakeBucket({NAME: b"", names(1)[0]: b""}))  # pyright: ignore[reportArgumentType]
    assert capsys.readouterr().out.splitlines() == [
        f"{names(1)[0]}  bucket",
        f"{NAME}  here, bucket",
    ]


# --- the commands -----------------------------------------------------------------


@pytest.fixture
def commands(url: URL, tmp_path: Path, fake_tools: list[str], monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("DATABASE_URL", url.render_as_string(hide_password=False))
    monkeypatch.setattr(backup, "FOLDER", tmp_path)
    get_settings.cache_clear()
    yield fake_tools
    get_settings.cache_clear()


def test_the_commands_back_up_list_and_restore(
    commands: list[str], spare: URL, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    main(["create"])
    [path] = tmp_path.iterdir()
    main(["list"])
    assert f"{path.name}  here" in capsys.readouterr().out
    to = spare.database or ""
    main(["restore", path.name, "--to", to], ask=lambda _q: to)
    out = capsys.readouterr().out
    assert "WARNING" in out and f"restored into {to}" in out


def test_nothing_happens_without_the_typed_name(
    commands: list[str], spare: URL, tmp_path: Path
) -> None:
    (tmp_path / NAME).touch()
    with pytest.raises(SystemExit, match="nothing was changed"):
        main(["restore", NAME, "--to", spare.database or ""], ask=lambda _q: "yes")
    assert commands == []


def test_a_full_database_is_refused_before_the_question(commands: list[str]) -> None:
    def ask(_question: str) -> str:
        raise AssertionError("asked")

    with pytest.raises(SystemExit, match="is not empty"):
        main(["restore", NAME], ask=ask)
    with pytest.raises(SystemExit, match="small letters"):
        main(["restore", NAME, "--to", 'x"; DROP'], ask=ask)


# --- telling the admin (JOB-169) --------------------------------------------------


@pytest.fixture
def results(engine: Engine) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            s.execute(delete(BackupRun))
            s.execute(update(User).where(User.name == "owner").values(email=None, is_admin=False))
            s.commit()

    wipe()
    yield engine
    wipe()


@pytest.fixture
def post(results: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[list[Mail]]:
    """Emails that are sent, to an admin with an address."""
    with Session(results) as s:
        s.execute(
            update(User).where(User.name == "owner").values(email="a@example.com", is_admin=True)
        )
        s.commit()
    for name, value in {
        "SMTP_HOST": "smtp.example.com",
        "SMTP_USER": "jobops@example.com",
        "SMTP_PASSWORD": "x",
        "MCP_TOKEN": "t" * 43,
        "SECRET_KEY": "k" * 43 + "=",
    }.items():
        monkeypatch.setenv(f"JOBOPS_{name}", value)
    get_settings.cache_clear()
    sent: list[Mail] = []
    monkeypatch.setattr(backup_alert, "send", lambda mail: sent.append(mail) or True)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    yield sent
    monkeypatch.undo()
    get_settings.cache_clear()


SEVEN = datetime(2027, 1, 3, 1, 30, tzinfo=UTC)  # 07:00 in India
NIGHT = SEVEN - timedelta(hours=5)


def test_a_backup_that_worked_is_no_news(results: Engine, post: list[Mail]) -> None:
    assert check_backups(results, SEVEN) == 0  # never used
    record(results, NIGHT - timedelta(days=1), "disk full")
    record(results, NIGHT)
    assert check_backups(results, SEVEN) == 0
    assert post == []


def test_a_failed_backup_is_told_every_day(results: Engine, post: list[Mail]) -> None:
    record(results, NIGHT - timedelta(days=1))
    record(results, NIGHT, "pg_dump failed: disk full")
    assert [check_backups(results, SEVEN + timedelta(days=n)) for n in range(2)] == [1, 1]
    assert post[0].to == "a@example.com"
    assert "disk full" in post[0].text
    assert "Last backup that worked: 02 January 2027, 02:00" in post[0].text


def test_a_backup_that_never_started_is_told(results: Engine, post: list[Mail]) -> None:
    record(results, NIGHT - timedelta(days=1))
    assert check_backups(results, SEVEN) == 1
    assert "not backed up in the last 24 hours" in post[0].text


def test_an_email_that_is_not_sent_is_tried_again(
    results: Engine, post: list[Mail], monkeypatch: pytest.MonkeyPatch
) -> None:
    record(results, NIGHT, "disk full")
    monkeypatch.setattr(backup_alert, "send", lambda _mail: False)  # pyright: ignore[reportUnknownLambdaType, reportUnknownArgumentType]
    with pytest.raises(backup_alert.AlertNotSent):
        check_backups(results, SEVEN)


def test_without_email_it_is_only_logged(results: Engine, caplog: pytest.LogCaptureFixture) -> None:
    record(results, NIGHT, "disk full")
    assert check_backups(results, SEVEN) == 0
    assert "disk full" in caplog.text
    assert "nobody was told" in caplog.text


def test_the_command_notes_how_it_went(
    commands: list[str], results: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    def noted() -> list[str | None]:
        with Session(results) as s:
            return list(s.scalars(select(BackupRun.problem).order_by(BackupRun.id)))

    main(["create"])
    assert noted() == [None]

    def full(*_a: object, **_k: object) -> str:
        raise BackupError("disk full")

    monkeypatch.setattr(backup, "run_tool", full)
    with pytest.raises(SystemExit, match="create failed: disk full"):
        main(["create"])
    assert noted() == [None, "disk full"]


def test_a_backup_counts_when_it_cannot_be_noted(
    commands: list[str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def no_table(*_a: object) -> None:
        raise SQLAlchemyError("no such table")

    monkeypatch.setattr(backup, "record", no_table)
    main(["create"])
    assert len(list(tmp_path.iterdir())) == 1
    assert "was not noted" in capsys.readouterr().err


def test_the_worker_looks_every_morning() -> None:
    from jobops import worker

    registry: Any = worker.app.periodic_registry
    crons = {task.task.name: task.cron for task in registry.periodic_tasks.values()}
    assert crons["backup.check"] == "0 7 * * *"


def test_the_worker_gets_what_the_email_settings_need() -> None:
    """Or it would not start: the settings refuse email without the token and the key."""
    compose = yaml.safe_load((Path(__file__).parents[1] / "compose.yaml").read_text("utf-8"))
    given = set(compose["services"]["worker"]["environment"])
    for name in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "MCP_TOKEN", "SECRET_KEY"):
        assert f"JOBOPS_{name}" in given
