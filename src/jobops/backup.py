"""Back up the database to a file and a private bucket, and restore it (JOB-92).

``make backup`` writes one compressed ``pg_dump`` to ``backups/``, checks that it can be read,
and uploads it when a bucket is set. ``make restore`` reads one into an **empty** database: it
never drops or overwrites anything. Both use the Postgres tools inside the ``db`` container,
so their version always matches the server and nothing has to be installed.

The result goes into the database, and the worker emails the admin when a backup failed or is
missing (``jobops.backup_alert``).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import SQLAlchemyError

from jobops.backup_alert import record
from jobops.bucket import Bucket, BucketError, bucket_from
from jobops.retention import megabytes
from jobops.settings import get_settings
from jobops.users import create_roles

FOLDER = Path("backups")
PREFIX = "jobops-"
NAME = re.compile(r"jobops-(\d{4}-\d{2}-\d{2})-\d{6}\.dump")
DATABASE = re.compile(r"[a-z_][a-z0-9_]{0,62}")
#: Runs a Postgres tool next to the server. -T: the dump is binary, not a terminal.
IN_DB = ("docker", "compose", "exec", "-T", "db")
#: What the owner would miss most, shown first; every table is counted.
MAIN_TABLES = ("posting", "prescore", "agent_score", "tailored_output", "role_resume",
               "application", "run")  # fmt: skip


class BackupError(Exception):
    """A backup or restore that did not happen, with the reason."""


def file_name(now: datetime) -> str:
    """Named by local date and time, so names sort by age."""
    return f"{PREFIX}{now:%Y-%m-%d-%H%M%S}.dump"


def too_old(names: Iterable[str], keep: int) -> list[str]:
    """Backups to delete: all but those of the last ``keep`` days that have one.

    Counting days, not files, means several backups on one day never push out older days, and
    a computer that was off for weeks still keeps ``keep`` days. Other files are left alone.
    """
    dated = {name: m[1] for name in names if (m := NAME.fullmatch(name))}
    kept = sorted(set(dated.values()))[-keep:]
    return sorted(name for name, day in dated.items() if day not in kept)


def table_counts(engine: Engine) -> dict[str, int]:
    """Rows in every table, to compare before and after."""
    with engine.connect() as conn:
        tables = conn.scalars(
            text("SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY 1")
        ).all()
        return {t: conn.scalar(text(f'SELECT count(*) FROM "{t}"')) or 0 for t in tables}  # noqa: S608 - names come from the catalog


def summary(counts: dict[str, int]) -> str:
    main = ", ".join(f"{t} {counts[t]:,}" for t in MAIN_TABLES if t in counts)
    return f"{main}; {sum(counts.values()):,} rows in {len(counts)} tables"


def run_tool(args: Sequence[str], *, source: Path | None = None, target: Path | None = None) -> str:
    """Run a Postgres tool in the db container, reading or writing a file here."""
    stdin = source.open("rb") if source else None
    stdout = target.open("wb") if target else None
    try:
        done = subprocess.run(  # noqa: S603 - fixed command, no shell
            [*IN_DB, *args],
            stdin=stdin or subprocess.DEVNULL,
            stdout=stdout or subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except FileNotFoundError as err:
        raise BackupError("docker is not installed or not on the PATH") from err
    finally:
        for f in (stdin, stdout):
            if f:
                f.close()
    if done.returncode:
        reason = done.stderr.decode(errors="replace").strip() or f"exit code {done.returncode}"
        raise BackupError(f"{args[0]} failed: {reason}")
    return (done.stdout or b"").decode(errors="replace")


def create(url: URL, folder: Path, now: datetime) -> Path:
    """Write one dump. It gets its real name only once it is complete and readable."""
    folder.mkdir(mode=0o700, exist_ok=True)
    path = folder / file_name(now)
    part = path.with_name(path.name + ".part")
    try:
        run_tool(
            ["pg_dump", "--format=custom", "-U", url.username or "", "-d", url.database or ""],
            target=part,
        )
        if "TABLE DATA" not in run_tool(["pg_restore", "--list"], source=part):
            raise BackupError("the dump holds no table data")
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)
    return path


def prune(folder: Path, bucket: Bucket | None, keep: int) -> tuple[int, int]:
    """Delete backups past ``keep`` days here and in the bucket; how many went from each."""
    here = too_old((p.name for p in folder.iterdir()), keep)
    for name in here:
        (folder / name).unlink()
    there = too_old(bucket.names(PREFIX), keep) if bucket else []
    for name in there:
        if bucket:
            bucket.delete(name)
    return len(here), len(there)


def fetch(file: str, folder: Path, bucket: Bucket | None) -> Path:
    """``file`` as a path, or by name from ``backups/``, or by name from the bucket."""
    for path in (Path(file), folder / file):
        if path.is_file():
            return path
    if not bucket or not NAME.fullmatch(file):
        raise BackupError(f"{file}: no such backup here; make backups lists them")
    if file not in bucket.names(file):
        raise BackupError(f"{file}: not in the bucket either; make backups lists them")
    folder.mkdir(mode=0o700, exist_ok=True)
    print(f"downloading {file} from the bucket")
    bucket.download(file, folder / file)
    return folder / file


def refuse_full(url: URL) -> bool:
    """Stop if the target holds anything. True when it exists, and so is empty."""
    admin = create_engine(url.set(database="postgres"))
    try:
        with admin.connect() as conn:
            exists = text("SELECT 1 FROM pg_database WHERE datname = :name")
            if not conn.scalar(exists, {"name": url.database}):
                return False
    finally:
        admin.dispose()
    engine = create_engine(url)
    try:
        found = len(table_counts(engine))
    finally:
        engine.dispose()
    if found:
        raise BackupError(
            f"database {url.database} is not empty ({found} tables), so nothing was changed. "
            "Restore into a new one with TO=another_name"
        )
    return True


def create_database(url: URL) -> None:
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    finally:
        admin.dispose()


def restore(path: Path, url: URL) -> dict[str, int]:
    """Restore into an empty database, all or nothing, and count what arrived."""
    if not refuse_full(url):
        create_database(url)
    engine = create_engine(url)
    try:
        with engine.begin() as conn:
            create_roles(conn)
    finally:
        engine.dispose()
    run_tool(
        ["pg_restore", "--exit-on-error", "--single-transaction", "--no-owner",
         "-U", url.username or "", "-d", url.database or ""],
        source=path,
    )  # fmt: skip
    engine = create_engine(url)
    try:
        return table_counts(engine)
    finally:
        engine.dispose()


def back_up(url: URL, folder: Path, bucket: Bucket | None, keep: int, now: datetime) -> None:
    engine = create_engine(url)
    try:
        counts = table_counts(engine)
    finally:
        engine.dispose()
    path = create(url, folder, now)
    print(f"backed up {url.database} to {path} ({megabytes(path.stat().st_size)})")
    print(summary(counts))
    if bucket:
        # A refused key gets a clear answer here; an upload is only cut off half way
        bucket.names(PREFIX)
        bucket.upload(path, path.name)
        print(f"uploaded to the bucket {bucket.name}")
    else:
        print("not uploaded: no bucket is set, so this copy is only on this computer")
    here, there = prune(folder, bucket, keep)  # only after the new copy is safe
    print(f"kept the last {keep} days; deleted {here} old copies here, {there} in the bucket")


def note(url: URL, now: datetime, problem: str | None = None) -> None:
    """Tell ``jobops.backup_alert`` how it went. A backup counts also when this does not work."""
    engine = create_engine(url)
    try:
        record(engine, now, problem)
    except SQLAlchemyError as err:
        print(f"the result was not noted in the database: {type(err).__name__}", file=sys.stderr)
    finally:
        engine.dispose()


def show(folder: Path, bucket: Bucket | None) -> None:
    here = {p.name for p in folder.iterdir()} if folder.is_dir() else set[str]()
    there = set(bucket.names(PREFIX)) if bucket else set[str]()
    names = sorted(n for n in here | there if NAME.fullmatch(n))
    for name in names:
        places = [w for w, held in (("here", here), ("bucket", there)) if name in held]
        print(f"{name}  {', '.join(places)}")
    if not names:
        print("no backups yet: make backup")


def confirmed(path: Path, url: URL, ask: Callable[[str], str]) -> bool:
    print(
        f"WARNING: this fills the database {url.database} on {url.host}:{url.port} from {path}.\n"
        "It must be empty or new: nothing is overwritten. Restore only files you made\n"
        "yourself, because a dump can run commands in the database.\n"
        "Stop the app and the worker first if they use this database."
    )
    return ask(f"Type {url.database} to go on: ").strip() == url.database


def main(argv: list[str] | None = None, ask: Callable[[str], str] = input) -> None:
    p = argparse.ArgumentParser(prog="python -m jobops.backup", description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("create", help="back up now, upload, delete old copies")
    sub.add_parser("list", help="backups here and in the bucket")
    r = sub.add_parser("restore", help="restore a backup into an empty database")
    r.add_argument("file", help="a path, or a name from the list")
    r.add_argument("--to", default="", help="database to fill (default: POSTGRES_DB)")
    a = p.parse_args(argv)

    settings = get_settings()
    url = make_url(settings.sqlalchemy_url())
    bucket = bucket_from(settings)
    try:
        if a.command == "create":
            now = datetime.now(UTC).astimezone(settings.jobops_timezone)
            try:
                back_up(url, FOLDER, bucket, settings.jobops_backup_keep_days, now)
            except (BackupError, BucketError) as err:
                note(url, now, str(err))
                raise
            note(url, now)
        elif a.command == "list":
            show(FOLDER, bucket)
        else:
            if a.to and not DATABASE.fullmatch(a.to):
                raise BackupError(f"{a.to!r}: use small letters, digits and _ for the name")
            target = url.set(database=a.to or url.database)
            refuse_full(target)  # before a long download or a question
            path = fetch(a.file, FOLDER, bucket)
            if not confirmed(path, target, ask):
                raise BackupError("stopped: nothing was changed")
            print(f"restored into {target.database}\n{summary(restore(path, target))}")
    except (BackupError, BucketError) as err:
        sys.exit(f"{a.command} failed: {err}")


if __name__ == "__main__":
    main()
