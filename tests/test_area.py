"""Target area (JOB-60): only postings in Bengaluru, Hyderabad or remote India are stored."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, delete, func, select, text
from sqlalchemy.orm import Session

from jobops.db.models import Company, Posting, PostingSource, RawFetch, Run
from jobops.ingest import start_run, store_run_postings
from jobops.postings import NormalizedPosting
from jobops.postings.area import (
    canonical_label,
    in_area,
    main,
    purge_outside,
    split_by_area,
    target_area,
)
from jobops.postings.dedupe import store_postings
from jobops.settings import get_settings
from jobops.sources.base import RunReport, SourcePosting, SourceResult

AREA = target_area(["Bengaluru, India", "Hyderabad, India", "Remote, India"])


def posting(external_id: str, *locations: str, source: str = "greenhouse") -> NormalizedPosting:
    return NormalizedPosting.model_validate(
        {
            "source": source,
            "external_id": external_id,
            "company": "Example Corp",
            "title": f"Software Engineer {external_id}",
            "locations": locations,
            "apply_url": f"https://boards.example.com/{external_id}",
        }
    )


# --- the area ------------------------------------------------------------------------


def test_default_area_is_bengaluru_hyderabad_and_remote_india() -> None:
    assert target_area() == {"Bengaluru, India", "Hyderabad, India", "Remote, India"}


def test_city_spellings_are_canonical() -> None:
    assert canonical_label("Bangalore,  India") == "Bengaluru, India"
    assert canonical_label("Secunderabad, India") == "Hyderabad, India"
    assert canonical_label("Remote, India") == "Remote, India"
    assert target_area(["bangalore, India", " "]) == {"Bengaluru, India"}


def test_area_comes_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOBOPS_TARGET_LOCATIONS", '["Pune, India", "Remote, Anywhere"]')
    get_settings.cache_clear()
    try:
        assert target_area() == {"Pune, India", "Remote, Anywhere"}
    finally:
        get_settings.cache_clear()


def test_an_empty_area_is_refused() -> None:
    with pytest.raises(ValueError, match="nothing would be stored"):
        target_area([])


def test_any_location_in_the_area_keeps_a_posting() -> None:
    assert in_area(posting("1", "Pune, India", "Bengaluru, India"), AREA)
    assert in_area(posting("2", "Remote, India"), AREA)
    assert not in_area(posting("3", "Pune, India"), AREA)
    assert not in_area(posting("4", "Remote, Anywhere"), AREA)
    assert not in_area(posting("5", "India"), AREA)
    assert not in_area(posting("6"), AREA)  # no location at all


def test_split_counts_what_is_outside_per_source() -> None:
    kept, outside = split_by_area(
        [
            posting("1", "Hyderabad, India"),
            posting("2", "Mumbai, India"),
            posting("3", "Remote, United States", source="lever"),
            posting("4", "Remote, India", source="lever"),
        ],
        AREA,
    )
    assert [p.external_id for p in kept] == ["1", "4"]
    assert outside == {"greenhouse": 1, "lever": 1}


# --- ingest ----------------------------------------------------------------------------


@pytest.fixture
def clean(engine: Engine) -> Engine:
    with Session(engine) as s:
        s.execute(delete(Posting))
        s.execute(delete(RawFetch))
        s.execute(delete(Run))
        s.execute(delete(Company))
        s.commit()
    return engine


def stored_ids(engine: Engine) -> set[str]:
    with Session(engine) as s:
        return set(s.scalars(select(PostingSource.external_id)))


def test_a_run_stores_only_postings_in_the_area(clean: Engine) -> None:
    def job(external_id: str, location: str) -> SourcePosting:
        return SourcePosting(
            source="greenhouse",
            external_id=external_id,
            title=f"Backend Engineer {external_id}",
            company="Example Corp",
            url=f"https://boards.example.com/{external_id}",
            locations=(location,),
        )

    result = SourceResult(
        "greenhouse",
        postings=[job("1", "Bangalore"), job("2", "Pune"), job("3", "Remote - India")],
        fetched=3,
        checked={"Example Corp"},
    )
    report = RunReport({"greenhouse": result})

    store_run_postings(clean, start_run(clean, "manual"), report)

    assert stored_ids(clean) == {"1", "3"}
    assert report.counts["greenhouse"] == {
        "fetched": 3,
        "outside": 1,
        "new": 2,
        "closed": 0,
        "errors": 0,
        "changed": 0,
        "calls": 0,
    }


# --- purge -----------------------------------------------------------------------------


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


def seed(engine: Engine) -> None:
    store_postings(
        engine,
        [
            posting("in-1", "Bengaluru, India"),
            posting("in-2", "Pune, India", "Remote, India"),
            posting("out-1", "Pune, India"),
            posting("out-2", "Remote, United States"),
        ],
    )


def test_purge_deletes_postings_outside_the_area(clean: Engine) -> None:
    seed(clean)
    report = purge_outside(clean, AREA)
    assert (report.postings, report.kept_tracked) == (2, 0)
    assert stored_ids(clean) == {"in-1", "in-2"}  # their listings went with them
    assert purge_outside(clean, AREA).postings == 0


def test_purge_dry_run_only_counts(clean: Engine) -> None:
    seed(clean)
    assert purge_outside(clean, AREA, dry_run=True).postings == 2
    assert len(stored_ids(clean)) == 4


def test_purge_never_deletes_tracked_postings(tracker: Engine) -> None:
    seed(tracker)
    with Session(tracker) as s:
        tracked = s.scalars(
            select(PostingSource.posting_id).where(PostingSource.external_id == "out-1")
        ).one()
    with tracker.begin() as conn:
        conn.execute(text("INSERT INTO test_application (posting_id) VALUES (:p)"), {"p": tracked})

    report = purge_outside(tracker, AREA)

    assert (report.postings, report.kept_tracked) == (1, 1)
    assert stored_ids(tracker) == {"in-1", "in-2", "out-1"}


def test_cli(
    clean: Engine,
    db_url: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seed(clean)
    monkeypatch.setenv("DATABASE_URL", db_url)
    get_settings.cache_clear()
    try:
        main(["show"])
        assert "Bengaluru, India; Hyderabad, India; Remote, India" in capsys.readouterr().out
        main(["purge", "--dry-run"])
        assert "would delete 2 postings outside it" in capsys.readouterr().out
        main(["purge"])
        assert "deleted 2 postings outside it" in capsys.readouterr().out
    finally:
        get_settings.cache_clear()
    with Session(clean) as s:
        assert s.scalar(select(func.count()).select_from(Posting)) == 2
