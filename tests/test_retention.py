"""14-day retention (JOB-34): old closed postings and raw responses go; tracked ones stay."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, delete, func, select, text
from sqlalchemy.orm import Session

from jobops.db.models import Posting, PostingSource, RawFetch, Run
from jobops.retention import main, purge, tracking_references

NOW = datetime(2026, 12, 30, 3, 0, tzinfo=UTC)
OLD = NOW - timedelta(days=15)
RECENT = NOW - timedelta(days=13)


@pytest.fixture
def clean(engine: Engine) -> Engine:
    with Session(engine) as s:
        s.execute(delete(Posting))
        s.execute(delete(RawFetch))
        s.execute(delete(Run))
        s.commit()
    return engine


@pytest.fixture
def tracker(clean: Engine) -> Iterator[Engine]:
    """A stand-in for a future tracker table (M5) that points at postings."""
    with clean.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE test_application ("
                " id serial PRIMARY KEY,"
                " posting_id bigint NOT NULL REFERENCES posting(id) ON DELETE RESTRICT)"
            )
        )
    yield clean
    with clean.begin() as conn:
        conn.execute(text("DROP TABLE test_application"))


def add_posting(
    engine: Engine, title: str, status: str = "closed", closed_at: datetime | None = OLD
) -> int:
    with Session(engine) as s:
        p = Posting(
            fingerprint=title.ljust(64, "0")[:64],
            company_name="Example Corp",
            title=title,
            apply_url="https://jobs.example.com/1",
            status=status,
            closed_at=closed_at,
        )
        p.sources.append(PostingSource(source="greenhouse", external_id=title, url="https://x"))
        s.add(p)
        s.commit()
        return p.id


def add_raw(engine: Engine, fetched_at: datetime) -> None:
    with Session(engine) as s:
        run = Run(trigger="manual")
        s.add(run)
        s.flush()
        s.add(
            RawFetch(
                run_id=run.id,
                source="greenhouse",
                url="https://boards-api.greenhouse.io/v1/boards/example/jobs",
                status_code=200,
                body="{}",
                body_sha256="0" * 64,
                fetched_at=fetched_at,
            )
        )
        s.commit()


def titles(engine: Engine) -> set[str]:
    with Session(engine) as s:
        return set(s.scalars(select(Posting.title)))


def raw_count(engine: Engine) -> int:
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(RawFetch)) or 0


def test_old_closed_postings_and_raw_responses_are_deleted(clean: Engine) -> None:
    add_posting(clean, "old closed")
    add_posting(clean, "recently closed", closed_at=RECENT)
    add_posting(clean, "open and old", status="new", closed_at=None)
    add_raw(clean, OLD)
    add_raw(clean, RECENT)

    report = purge(clean, days=14, now=NOW)

    assert (report.postings, report.raw_fetches, report.kept_tracked) == (1, 1, 0)
    assert titles(clean) == {"recently closed", "open and old"}
    assert raw_count(clean) == 1
    with Session(clean) as s:  # listings went with their posting
        assert set(s.scalars(select(PostingSource.external_id))) == {
            "recently closed",
            "open and old",
        }


def test_runs_are_kept(clean: Engine) -> None:
    add_raw(clean, OLD)
    purge(clean, days=14, now=NOW)
    with Session(clean) as s:
        assert s.scalar(select(func.count()).select_from(Run)) == 1


def test_tracked_postings_are_never_deleted(tracker: Engine) -> None:
    tracked = add_posting(tracker, "applied to")
    add_posting(tracker, "not tracked")
    with tracker.begin() as conn:
        conn.execute(
            text("INSERT INTO test_application (posting_id) VALUES (:id)"), {"id": tracked}
        )

    report = purge(tracker, days=14, now=NOW)

    assert (report.postings, report.kept_tracked) == (1, 1)
    assert titles(tracker) == {"applied to"}


def test_tracking_tables_are_found_in_the_catalog(tracker: Engine) -> None:
    with tracker.connect() as conn:
        refs = tracking_references(conn)
    # posting_source and prescore are owned; eval labels (JOB-39) track, like applications
    assert refs == [
        ("application", "posting_id"),
        ("eval_label", "posting_id"),
        ("job_note", "posting_id"),
        ("role_resume", "posting_id"),
        ("tailored_output", "posting_id"),
        ("test_application", "posting_id"),
    ]


def test_dry_run_deletes_nothing(clean: Engine) -> None:
    add_posting(clean, "old closed")
    add_raw(clean, OLD)

    report = purge(clean, days=14, now=NOW, dry_run=True)

    assert (report.postings, report.raw_fetches, report.dry_run) == (1, 1, True)
    assert titles(clean) == {"old closed"}
    assert raw_count(clean) == 1


def test_running_twice_is_harmless(clean: Engine) -> None:
    add_posting(clean, "old closed")
    assert purge(clean, days=14, now=NOW).postings == 1
    assert purge(clean, days=14, now=NOW).postings == 0


def test_retention_days_come_from_settings(clean: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBOPS_RETENTION_DAYS", "20")
    from jobops.settings import get_settings

    get_settings.cache_clear()
    try:
        add_posting(clean, "closed 15 days ago")
        assert purge(clean, now=NOW).postings == 0  # within 20 days
    finally:
        get_settings.cache_clear()


def test_zero_days_is_refused(clean: Engine) -> None:
    with pytest.raises(ValueError, match="at least 1 day"):
        purge(clean, days=0)


def test_cli_dry_run(
    clean: Engine, db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DATABASE_URL", db_url)
    from jobops.settings import get_settings

    get_settings.cache_clear()
    try:
        main(["--dry-run", "--days", "14"])
    finally:
        get_settings.cache_clear()
    out = capsys.readouterr().out
    assert "would delete 0 closed postings closed before" in out
    assert "would delete 0 raw responses (0.0 MB) fetched before" in out


def test_raw_responses_can_be_kept_fewer_days(clean: Engine) -> None:
    add_posting(clean, "closed 10 days ago", closed_at=NOW - timedelta(days=10))
    add_raw(clean, NOW - timedelta(days=10))
    add_raw(clean, NOW - timedelta(days=8))
    add_raw(clean, NOW - timedelta(days=6))

    report = purge(clean, days=14, raw_days=7, now=NOW)

    assert (report.postings, report.raw_fetches, report.raw_kept) == (0, 2, 1)
    assert report.raw_cutoff == NOW - timedelta(days=7) and report.cutoff == OLD + timedelta(1)
    assert titles(clean) == {"closed 10 days ago"}  # postings keep their own 14 days
    assert raw_count(clean) == 1


def test_the_dry_run_says_how_much_space_would_go(clean: Engine) -> None:
    add_raw(clean, OLD)
    add_raw(clean, OLD)
    add_raw(clean, RECENT)

    report = purge(clean, days=14, now=NOW, dry_run=True)

    assert (report.raw_fetches, report.raw_kept) == (2, 1)
    assert report.raw_bytes > report.raw_kept_bytes > 0
    assert raw_count(clean) == 3


def test_raw_days_come_from_settings(clean: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBOPS_RAW_RETENTION_DAYS", "3")
    from jobops.settings import get_settings

    get_settings.cache_clear()
    try:
        add_raw(clean, NOW - timedelta(days=4))
        add_raw(clean, NOW - timedelta(days=2))
        assert purge(clean, days=14, now=NOW).raw_fetches == 1
    finally:
        get_settings.cache_clear()


def test_unset_raw_days_follow_the_retention_days(monkeypatch: pytest.MonkeyPatch) -> None:
    from jobops.settings import Settings

    monkeypatch.setenv("JOBOPS_RAW_RETENTION_DAYS", "")  # how compose passes it unset
    assert Settings(_env_file=None).jobops_raw_retention_days is None  # pyright: ignore[reportCallIssue]


def test_zero_raw_days_is_refused(clean: Engine) -> None:
    with pytest.raises(ValueError, match="at least 1 day"):
        purge(clean, days=14, raw_days=0)


def test_recent_raw_responses_can_still_be_replayed(clean: Engine) -> None:
    add_raw(clean, OLD)
    add_raw(clean, NOW - timedelta(days=2))
    purge(clean, days=14, raw_days=7, now=NOW)
    with Session(clean) as s:
        left = s.scalars(select(RawFetch.fetched_at)).all()
    assert left == [NOW - timedelta(days=2)]


def test_the_command_prints_both_cutoffs_and_sizes(
    clean: Engine, db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    now = datetime.now(UTC)
    add_raw(clean, now - timedelta(days=10))
    add_raw(clean, now - timedelta(days=2))
    monkeypatch.setenv("DATABASE_URL", db_url)
    from jobops.settings import get_settings

    get_settings.cache_clear()
    try:
        main(["--dry-run", "--raw-days", "7"])
    finally:
        get_settings.cache_clear()
    out = capsys.readouterr().out
    raw_cutoff = f"{now - timedelta(days=7):%Y-%m-%d}"
    assert "would delete 1 raw responses (" in out and f"MB) fetched before {raw_cutoff}" in out
    assert "; 1 (" in out and "MB) stay" in out
    assert raw_count(clean) == 2
