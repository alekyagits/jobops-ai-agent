"""Replay of stored raw responses (JOB-35)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.orm import Session

from jobops.db.models import Company, Posting, PostingSource, RawFetch, Run
from jobops.replay import NothingToReplay, main, replay_run

FIXTURES = Path(__file__).parent / "fixtures"
GREENHOUSE = (FIXTURES / "greenhouse" / "jobs.json").read_text(encoding="utf-8")
LEVER = (FIXTURES / "lever" / "postings.json").read_text(encoding="utf-8")
LONG_AGO = datetime(2026, 1, 1, tzinfo=UTC)


@pytest.fixture
def clean(engine: Engine) -> Engine:
    with Session(engine) as s:
        s.execute(delete(Posting))
        s.execute(delete(RawFetch))
        s.execute(delete(Run))
        s.execute(delete(Company))
        s.commit()
    return engine


def stored_run(engine: Engine, *responses: tuple[str, int, str]) -> tuple[int, int]:
    """A run with raw responses (source, status, body) for Example Corp."""
    with Session(engine) as s:
        company = Company(name="Example Corp", ats="greenhouse", board_slug="example")
        run = Run(trigger="manual")
        s.add_all([company, run])
        s.flush()
        for source, status, body in responses:
            s.add(
                RawFetch(
                    run_id=run.id,
                    company_id=company.id,
                    source=source,
                    url=f"https://{source}.example.com/jobs",
                    status_code=status,
                    body=body,
                    body_sha256="0" * 64,
                )
            )
        s.commit()
        return run.id, company.id


def counts(engine: Engine) -> tuple[int, int]:
    with Session(engine) as s:
        return (
            s.scalar(select(func.count()).select_from(Posting)) or 0,
            s.scalar(select(func.count()).select_from(PostingSource)) or 0,
        )


def test_replay_is_idempotent(clean: Engine) -> None:
    run_id, company_id = stored_run(clean, ("greenhouse", 200, GREENHOUSE), ("lever", 200, LEVER))

    first = replay_run(clean, run_id)
    after_first = counts(clean)
    second = replay_run(clean, run_id)

    assert first.stored and second.stored
    assert first.stored.new == first.stored.postings > 0
    assert (second.stored.new, second.stored.changed) == (0, 0)
    assert counts(clean) == after_first
    with Session(clean) as s:
        assert set(s.scalars(select(Posting.status))) == {"new"}
        assert {p.company_id for p in s.scalars(select(Posting))} == {company_id}


def test_a_parser_fix_updates_stored_content(clean: Engine) -> None:
    run_id, _ = stored_run(clean, ("lever", 200, LEVER))
    replay_run(clean, run_id)
    with Session(clean) as s:  # as if an older parser had missed the experience range
        s.execute(update(Posting).values(experience_min=None, experience_max=None))
        s.commit()

    report = replay_run(clean, run_id)

    assert report.stored and report.stored.changed >= 1
    with Session(clean) as s:
        devops = s.scalars(select(Posting).where(Posting.experience_min.is_not(None))).one()
        assert (devops.experience_min, devops.experience_max, devops.status) == (1, 3, "updated")


def test_replay_does_not_touch_seen_times_misses_or_closed(clean: Engine) -> None:
    run_id, _ = stored_run(clean, ("greenhouse", 200, GREENHOUSE))
    replay_run(clean, run_id)
    with Session(clean) as s:
        s.execute(
            update(Posting).values(status="closed", closed_at=LONG_AGO, last_seen_at=LONG_AGO)
        )
        s.execute(
            update(PostingSource).values(missed_runs=2, last_seen_at=LONG_AGO, last_run_id=None)
        )
        s.commit()

    replay_run(clean, run_id)

    with Session(clean) as s:
        for p in s.scalars(select(Posting)):
            assert (p.status, p.closed_at, p.last_seen_at) == ("closed", LONG_AGO, LONG_AGO)
        for ps in s.scalars(select(PostingSource)):
            assert (ps.missed_runs, ps.last_seen_at, ps.last_run_id) == (2, LONG_AGO, None)


def test_one_source_only(clean: Engine) -> None:
    run_id, _ = stored_run(clean, ("greenhouse", 200, GREENHOUSE), ("lever", 200, LEVER))
    report = replay_run(clean, run_id, source="lever")
    assert set(report.responses) == {"lever"}
    with Session(clean) as s:
        assert set(s.scalars(select(PostingSource.source))) == {"lever"}


def test_dry_run_writes_nothing(clean: Engine) -> None:
    run_id, _ = stored_run(clean, ("greenhouse", 200, GREENHOUSE))
    report = replay_run(clean, run_id, dry_run=True)
    assert report.parsed["greenhouse"] == 2 and report.stored is None
    assert counts(clean) == (0, 0)


def test_unreadable_and_error_responses_are_reported_not_raised(clean: Engine) -> None:
    run_id, _ = stored_run(
        clean,
        ("greenhouse", 200, GREENHOUSE),
        ("lever", 200, "{not json"),
        ("ashby", 200, '{"no": "jobs key"}'),
        ("greenhouse", 503, "Service Unavailable"),
    )
    report = replay_run(clean, run_id)
    assert report.parsed["greenhouse"] == 2
    assert sorted(line.split()[0] for line in report.unreadable) == ["ashby", "lever"]
    assert report.skipped == 1


def test_keka_careers_page_is_skipped_and_links_keep_the_slug(clean: Engine) -> None:
    run_id, company_id = stored_run(clean)
    site = "https://example.keka.com/careers/"
    jobs = (FIXTURES / "keka" / "jobs.json").read_text(encoding="utf-8")
    with Session(clean) as s:
        for url, body in ((site, "<html></html>"), (f"{site}api/embedjobs/default/active/x", jobs)):
            s.add(
                RawFetch(
                    run_id=run_id,
                    company_id=company_id,
                    source="keka",
                    url=url,
                    status_code=200,
                    body=body,
                    body_sha256="0" * 64,
                )
            )
        s.commit()

    report = replay_run(clean, run_id)

    assert (report.responses["keka"], report.parsed["keka"], report.unreadable) == (1, 3, [])
    with Session(clean) as s:
        urls = set(s.scalars(select(Posting.apply_url)))
    assert urls == {f"{site}jobdetails/1001", f"{site}jobdetails/1002"}


def test_defaults_to_the_latest_run(clean: Engine) -> None:
    older, _ = stored_run(clean, ("greenhouse", 200, GREENHOUSE))
    with Session(clean) as s:
        company = s.scalars(select(Company)).one()
        run = Run(trigger="manual")
        s.add(run)
        s.flush()
        s.add(
            RawFetch(
                run_id=run.id,
                company_id=company.id,
                source="lever",
                url="https://lever.example.com/jobs",
                status_code=200,
                body=LEVER,
                body_sha256="0" * 64,
            )
        )
        s.commit()
        newer = run.id
    assert replay_run(clean, dry_run=True).run_id == newer
    report = replay_run(clean, older, dry_run=True)
    assert not report.latest


def test_missing_or_expired_runs_explain_themselves(clean: Engine) -> None:
    with pytest.raises(NothingToReplay, match="no stored responses"):
        replay_run(clean)
    run_id, _ = stored_run(clean, ("greenhouse", 200, GREENHOUSE))
    with Session(clean) as s:  # retention has deleted its responses
        s.execute(delete(RawFetch))
        s.commit()
    with pytest.raises(NothingToReplay, match="past retention"):
        replay_run(clean, run_id)
    with pytest.raises(NothingToReplay, match="no such run"):
        replay_run(clean, run_id + 1000)
    with pytest.raises(ValueError, match="no adapter"):
        replay_run(clean, run_id, source="nope")


def test_cli(
    clean: Engine, db_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_id, _ = stored_run(clean, ("greenhouse", 200, GREENHOUSE))
    monkeypatch.setenv("DATABASE_URL", db_url)
    from jobops.settings import get_settings

    get_settings.cache_clear()
    try:
        main(["--run", str(run_id)])
        main(["--run", str(run_id)])
        with pytest.raises(SystemExit, match="nothing to replay"):
            main(["--run", str(run_id + 1000)])
    finally:
        get_settings.cache_clear()
    out = capsys.readouterr().out
    assert f"replayed run {run_id}" in out
    assert "greenhouse: 1 responses, 2 postings" in out
    assert "stored 2 postings: 2 new, 0 changed" in out
    assert "stored 2 postings: 0 new, 0 changed" in out
