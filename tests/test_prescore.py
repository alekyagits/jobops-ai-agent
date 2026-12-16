"""Stored pre-scores (JOB-38): what gets scored, when it is re-scored, and where it runs."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.orm import Session

from jobops.db.models import Posting, Prescore, Profile, RawFetch, Run
from jobops.ingest import start_run, store_run_postings
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.retention import purge
from jobops.scoring import prescore as prescore_module
from jobops.scoring.__main__ import main
from jobops.scoring.prescore import MAX_AGE, bank_skills, score_stale, top
from jobops.settings import get_settings
from jobops.sources.base import RunReport, SourcePosting, SourceResult

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)


def posting(external_id: str, title: str, **overrides: object) -> NormalizedPosting:
    fields: dict[str, object] = {
        "source": "greenhouse",
        "external_id": external_id,
        "company": "Example Corp",
        "title": title,
        "locations": ("Hyderabad, India",),
        "work_mode": "hybrid",
        "experience_min": 1.0,
        "experience_max": 3.0,
        "skills": ("Kubernetes", "Python"),
        "apply_url": f"https://boards.example.com/{external_id}",
        "posted_at": NOW - timedelta(days=1),
    }
    fields.update(overrides)
    return NormalizedPosting.model_validate(fields)


@pytest.fixture
def clean(engine: Engine) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            for table in (Posting, Profile, RawFetch, Run):
                s.execute(delete(table))
            s.commit()

    wipe()
    yield engine
    wipe()


@pytest.fixture
def scored(clean: Engine) -> Engine:
    """The example profile and three postings, scored at NOW."""
    sync_profiles(clean, [EXAMPLE])
    store_postings(
        clean,
        [
            posting("1", "Site Reliability Engineer"),
            posting("2", "Principal Software Engineer", experience_min=12.0, experience_max=None),
            posting("3", "Account Executive", skills=()),
        ],
    )
    score_stale(clean, now=NOW)
    return clean


def count(engine: Engine) -> int:
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(Prescore)) or 0


def test_nothing_to_score_without_profiles(clean: Engine) -> None:
    store_postings(clean, [posting("1", "Software Engineer")])
    report = score_stale(clean, now=NOW)
    assert (report.scored, report.profiles) == (0, [])


def test_every_open_posting_is_scored_and_ranked(scored: Engine) -> None:
    assert count(scored) == 3
    ranked = top(scored, "example", now=NOW)
    assert [r.title for r in ranked] == [
        "Site Reliability Engineer",
        "Principal Software Engineer",
        "Account Executive",
    ]
    best = ranked[0]
    assert best.total == sum(best.points.values())
    assert best.points["role_fit"] == 30.0
    assert best.matched_skills == ["Kubernetes", "Python"]
    assert best.details["role_fit"]["why"] == "matches DevOps/SRE"
    assert best.details["location"]["fraction"] == 1.0
    assert ranked[-1].points["role_fit"] == 0.0


def test_only_new_or_changed_postings_are_rescored(scored: Engine) -> None:
    again = score_stale(scored, now=NOW + timedelta(hours=1))
    assert (again.scored, again.unchanged) == (0, 3)

    store_postings(scored, [posting("4", "SDET")])  # new
    with Session(scored) as s:  # changed
        s.execute(
            update(Posting).where(Posting.title == "Account Executive").values(title="QA Engineer")
        )
        s.commit()
    report = score_stale(scored, now=NOW + timedelta(hours=2))
    assert (report.scored, report.unchanged) == (2, 2)
    assert top(scored, "example", 2, now=NOW)[1].title in {"SDET", "QA Engineer"}


def test_day_old_scores_are_refreshed_for_freshness(scored: Engine) -> None:
    later = NOW + MAX_AGE + timedelta(minutes=1)
    assert score_stale(scored, now=later).scored == 3
    with Session(scored) as s:
        assert s.scalar(select(func.min(Prescore.scored_at))) == later


def test_force_and_profile_filter(scored: Engine) -> None:
    assert score_stale(scored, ["example"], force=True, now=NOW).scored == 3
    with pytest.raises(LookupError, match="no such profile: nobody"):
        score_stale(scored, ["nobody"])


def test_closed_postings_are_not_scored(clean: Engine) -> None:
    sync_profiles(clean, [EXAMPLE])
    store_postings(clean, [posting("1", "Software Engineer"), posting("2", "SDET")])
    with Session(clean) as s:
        s.execute(update(Posting).where(Posting.title == "SDET").values(status="closed"))
        s.commit()
    assert score_stale(clean, now=NOW).scored == 1


def test_a_profile_change_rescores(scored: Engine, tmp_path: Path) -> None:
    edited = tmp_path / "example.yaml"
    edited.write_text(
        EXAMPLE.read_text(encoding="utf-8")
        .replace("role_fit: 30", "role_fit: 25")
        .replace("freshness: 5", "freshness: 10"),
        encoding="utf-8",
    )
    sync_profiles(scored, [edited])
    assert score_stale(scored, now=NOW).scored == 3
    assert top(scored, "example", now=NOW)[0].points["role_fit"] == 25.0


def test_bank_skills_come_from_skill_entries_and_bullets() -> None:
    assert bank_skills(
        [("skill", "Python", []), ("bullet", "Built it", ["python", "Docker"]), ("role", "x", [])]
    ) == ["Docker", "Python"]


def test_scores_do_not_protect_postings_from_retention(scored: Engine) -> None:
    with Session(scored) as s:
        s.execute(update(Posting).values(status="closed", closed_at=NOW - timedelta(days=20)))
        s.commit()
    assert purge(scored, days=14, now=NOW).postings == 3
    assert count(scored) == 0


def test_ingest_runs_score_what_they_store(clean: Engine) -> None:
    sync_profiles(clean, [EXAMPLE])
    job = SourcePosting(
        source="greenhouse",
        external_id="9",
        title="DevOps Engineer",
        company="Example Corp",
        url="https://boards.example.com/9",
        locations=("Hyderabad",),
        description_html="<p>Kubernetes and Python.</p>",
    )
    report = RunReport({"greenhouse": SourceResult("greenhouse", postings=[job], fetched=1)})
    store_run_postings(clean, start_run(clean), report)
    assert count(clean) == 1


def test_a_scoring_error_does_not_fail_the_run(
    clean: Engine, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*_: object, **__: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(prescore_module, "score_stale", broken)
    report = RunReport({"greenhouse": SourceResult("greenhouse")})
    store_run_postings(clean, start_run(clean), report)
    assert "pre-scoring failed" in caplog.text


def test_cli(
    scored: Engine,
    db_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DATABASE_URL", db_url)
    get_settings.cache_clear()
    try:
        main(["score", "--all"])
        assert "example: 3 scored, 0 unchanged" in capsys.readouterr().out
        main(["top", "--profile", "example", "-n", "1", "--why"])
        out = capsys.readouterr().out
        assert "Site Reliability Engineer  (Example Corp)" in out
        assert "role_fit: matches DevOps/SRE" in out
        with pytest.raises(SystemExit, match="no such profile"):
            main(["top", "--profile", "nobody"])
    finally:
        get_settings.cache_clear()


def test_top_leaves_out_old_postings(scored: Engine) -> None:
    assert len(top(scored, "example", now=NOW + timedelta(days=59))) == 3
    assert top(scored, "example", now=NOW + timedelta(days=60)) == []
