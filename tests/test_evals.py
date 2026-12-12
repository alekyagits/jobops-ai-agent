"""Eval set and precision@10 (JOB-39): labelling, measuring, history."""

from __future__ import annotations

import csv
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.orm import Session

from jobops.db.models import EvalLabel, EvalResult, Posting, Profile, RawFetch, Run
from jobops.evals import (
    EvalError,
    evaluate,
    export_csv,
    history,
    import_csv,
    label_interactively,
    main,
    parse_label,
    precision_at_k,
    record,
    sample,
    save_labels,
)
from jobops.ingest import start_run, store_run_postings
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.retention import purge
from jobops.scoring.prescore import score_stale
from jobops.settings import get_settings
from jobops.sources.base import RunReport, SourceResult

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)

TITLES = [
    "Site Reliability Engineer",
    "DevOps Engineer",
    "Software Engineer",
    "SDET",
    "Machine Learning Engineer",
    "Backend Developer",
    "QA Engineer",
    "Data Scientist",
    "Hardware Engineer",
    "Senior Software Engineer",
    "Staff Engineer",
    "Director of Engineering",
    "Product Manager",
    "Account Executive",
    "Recruiter",
]


def posting(i: int, title: str) -> NormalizedPosting:
    return NormalizedPosting.model_validate(
        {
            "source": "greenhouse",
            "external_id": str(i),
            "company": "Example Corp",
            "title": title,
            "locations": ("Hyderabad, India",),
            "work_mode": "hybrid",
            "skills": ("Kubernetes", "Python"),
            "apply_url": f"https://boards.example.com/{i}",
            "posted_at": NOW - timedelta(days=1),
        }
    )


@pytest.fixture
def ready(engine: Engine) -> Iterator[Engine]:
    """The example profile and 15 scored postings, from great fits to non-engineering."""

    def wipe() -> None:
        with Session(engine) as s:
            for table in (Posting, Profile, RawFetch, Run):
                s.execute(delete(table))
            s.commit()

    wipe()
    sync_profiles(engine, [EXAMPLE])
    store_postings(engine, [posting(i, t) for i, t in enumerate(TITLES)])
    score_stale(engine, now=NOW)
    yield engine
    wipe()


def fingerprints(engine: Engine) -> dict[str, str]:
    with Session(engine) as s:
        return dict(s.execute(select(Posting.title, Posting.fingerprint)).all())


def label_all(engine: Engine, good: int = 6, maybe: int = 2) -> None:
    """Label in title order: the first `good` good, the next `maybe` maybe, the rest bad."""
    fps = fingerprints(engine)
    labels: dict[str, tuple[str, str | None]] = {}
    for i, title in enumerate(TITLES):
        label = "good" if i < good else "maybe" if i < good + maybe else "bad"
        labels[fps[title]] = (label, None)
    save_labels(engine, "example", labels, now=NOW)


# --- pure ------------------------------------------------------------------------------


def test_precision_counts_maybe_as_half() -> None:
    assert precision_at_k(["good"] * 7 + ["bad"] * 3) == 0.7
    assert precision_at_k(["good", "maybe", "bad", "bad"]) == 0.375  # fewer than 10
    assert precision_at_k(["good"] * 10 + ["bad"] * 90) == 1.0
    assert precision_at_k([]) == 0.0


@pytest.mark.parametrize(
    ("raw", "label"),
    [("good", "good"), (" G ", "good"), ("Maybe", "maybe"), ("b", "bad"), ("", None)],
)
def test_labels_accept_shorthand(raw: str, label: str | None) -> None:
    assert parse_label(raw) == label


def test_unknown_labels_are_refused() -> None:
    with pytest.raises(EvalError, match="use good, maybe or bad"):
        parse_label("yes")


# --- sampling and the spreadsheet ------------------------------------------------------


def test_sample_spreads_over_the_ranking_and_skips_labelled(ready: Engine) -> None:
    picked = sample(ready, "example", n=10)
    titles = {c.title for c in picked}
    assert len(picked) == 10
    assert "Site Reliability Engineer" in titles or "DevOps Engineer" in titles  # top
    assert titles & {"Product Manager", "Account Executive", "Recruiter"}  # bottom
    assert sample(ready, "example", n=10) == picked  # same seed, same set
    save_labels(ready, "example", {picked[0].fingerprint: ("good", None)})
    assert picked[0].fingerprint not in {c.fingerprint for c in sample(ready, "example", 50)}


def test_csv_round_trip(ready: Engine, tmp_path: Path) -> None:
    path, count = export_csv(ready, "example", tmp_path / "labels.csv", n=15)
    assert count == 15
    with path.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    assert all(r["label"] == "" for r in rows)
    assert rows[0]["score"] and rows[0]["title"]

    for i, row in enumerate(rows):
        row["label"] = ["g", "Maybe", "BAD", ""][i % 4]
    rows[0]["note"] = "would apply today"
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    report = import_csv(ready, "example", path)
    assert (report.saved, report.blank) == (12, 3)
    assert report.counts == {"good": 4, "maybe": 4, "bad": 4}
    with Session(ready) as s:
        note = s.scalar(
            select(EvalLabel.note).where(EvalLabel.fingerprint == rows[0]["fingerprint"])
        )
    assert note == "would apply today"


def test_a_bad_row_imports_nothing(ready: Engine, tmp_path: Path) -> None:
    path, _ = export_csv(ready, "example", tmp_path / "labels.csv", n=3)
    text = path.read_text(encoding="utf-8-sig").splitlines()
    text[1] = "good" + text[1]
    text[2] = "yes" + text[2]
    path.write_text("\n".join(text), encoding="utf-8-sig")
    with pytest.raises(EvalError, match="line 3: unknown label 'yes'"):
        import_csv(ready, "example", path)
    with Session(ready) as s:
        assert s.scalar(select(func.count()).select_from(EvalLabel)) == 0


def test_unknown_postings_are_refused(ready: Engine) -> None:
    with pytest.raises(EvalError, match="no longer stored"):
        save_labels(ready, "example", {"f" * 64: ("good", None)})


def test_relabelling_replaces(ready: Engine) -> None:
    fp = fingerprints(ready)["SDET"]
    save_labels(ready, "example", {fp: ("bad", None)})
    save_labels(ready, "example", {fp: ("good", "changed my mind")})
    with Session(ready) as s:
        rows = s.execute(select(EvalLabel.label, EvalLabel.note)).all()
    assert rows == [("good", "changed my mind")]


def test_label_one_at_a_time(ready: Engine) -> None:
    answers = iter(["g", "nope", "m", "s", "b", "q"])
    shown: list[str] = []
    done = label_interactively(
        ready, "example", n=10, ask=lambda _: next(answers), say=shown.append
    )
    assert done == {"good": 1, "maybe": 1, "bad": 1}
    assert any("use good, maybe or bad" in line for line in shown)
    with Session(ready) as s:
        assert s.scalar(select(func.count()).select_from(EvalLabel)) == 3


# --- evaluation ------------------------------------------------------------------------


def test_good_rules_give_high_precision(ready: Engine) -> None:
    label_all(ready)  # engineering roles good, non-engineering bad
    ev = evaluate(ready, "example")
    assert ev.labelled == 15
    assert ev.counts == {"good": 6, "maybe": 2, "bad": 7}
    assert ev.precision_at_10 >= 0.6
    assert ev.ranking[0].label == "good"
    assert ev.ranking[-1].label == "bad"
    assert ev.good_in_bottom_half == 0


def test_the_eval_set_survives_deleted_postings(ready: Engine) -> None:
    label_all(ready)
    before = evaluate(ready, "example")
    with Session(ready) as s:
        s.execute(delete(Posting))
        s.commit()
        assert s.scalar(select(func.count()).where(EvalLabel.posting_id.is_(None))) == 15
    assert evaluate(ready, "example") == before


def test_labels_protect_postings_from_retention(ready: Engine) -> None:
    save_labels(ready, "example", {fingerprints(ready)["SDET"]: ("good", None)})
    with Session(ready) as s:
        s.execute(update(Posting).values(status="closed", closed_at=NOW - timedelta(days=30)))
        s.commit()
    report = purge(ready, days=14, now=NOW)
    assert (report.postings, report.kept_tracked) == (14, 1)


def test_results_are_stored_and_kept_as_history(ready: Engine) -> None:
    assert record(ready, "example") is None  # no labels yet
    label_all(ready)
    first = record(ready, "example")
    assert first is not None
    assert first.labelled == 15
    assert first.weights["role_fit"] == 30
    assert len(first.details["top"]) == 10
    assert set(first.details) == {"top", "bad_ranked_high", "good_ranked_low"}
    label_all(ready, good=2, maybe=0)  # stricter labels: precision drops
    second = record(ready, "example")
    assert second is not None
    assert second.precision_at_10 < first.precision_at_10
    assert [r.id for r in history(ready, "example")] == [second.id, first.id]


def test_every_ingest_run_records_a_result(ready: Engine) -> None:
    label_all(ready)
    run_id = start_run(ready)
    store_run_postings(ready, run_id, RunReport({"greenhouse": SourceResult("greenhouse")}))
    with Session(ready) as s:
        assert s.scalars(select(EvalResult.run_id)).all() == [run_id]


def test_cli(
    ready: Engine,
    db_url: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("DATABASE_URL", db_url)
    get_settings.cache_clear()
    try:
        main(["report", "--profile", "example"])
        assert "no results for example yet" in capsys.readouterr().out
        out_file = tmp_path / "x.csv"
        main(["export", "--profile", "example", "-n", "5", "--out", str(out_file)])
        assert f"wrote 5 postings to {out_file}" in capsys.readouterr().out
        label_all(ready)
        main(["run", "--profile", "example"])
        assert "precision@10" in capsys.readouterr().out
        main(["report", "--profile", "example"])
        out = capsys.readouterr().out
        assert "history (newest first):" in out
        assert "manual" in out
        with pytest.raises(SystemExit, match="no such profile"):
            main(["report", "--profile", "nobody"])
    finally:
        get_settings.cache_clear()
