"""Fingerprints and idempotent upserts (JOB-32)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine, delete, func, select
from sqlalchemy.orm import Session

from jobops.db.models import Company, Posting, PostingSource, RawFetch, Run
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import (
    fingerprint,
    normalize_company,
    normalize_run,
    normalize_title,
    store_postings,
)

FIXTURES = Path(__file__).parent / "fixtures"


def posting(**overrides: object) -> NormalizedPosting:
    fields: dict[str, object] = {
        "source": "greenhouse",
        "external_id": "1",
        "company": "Example Corp",
        "title": "Senior Software Engineer, Backend",
        "locations": ("Bengaluru, India",),
        "apply_url": "https://boards.example.com/1",
        "description_text": "Build services.",
    }
    fields.update(overrides)
    return NormalizedPosting.model_validate(fields)


@pytest.fixture
def clean(engine: Engine) -> Engine:
    with Session(engine) as s:
        s.execute(delete(Posting))
        s.execute(delete(RawFetch))
        s.execute(delete(Run))
        s.execute(delete(Company))
        s.commit()
    return engine


def counts(engine: Engine) -> tuple[int, int]:
    with Session(engine) as s:
        return (
            s.scalar(select(func.count()).select_from(Posting)) or 0,
            s.scalar(select(func.count()).select_from(PostingSource)) or 0,
        )


# --- fingerprint -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("Sr. Software Engineer - Backend", "Senior Software Engineer, Backend"),
        ("SRE  (Platform)", "sre platform"),
        ("R&D Manager", "R and D Mgr"),
    ],
)
def test_same_job_same_title(a: str, b: str) -> None:
    assert normalize_title(a) == normalize_title(b)


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("C++ Developer", "C Developer"),
        ("C# Developer", "C Developer"),
        (".NET Developer", "Net Developer"),
    ],
)
def test_language_symbols_are_kept(a: str, b: str) -> None:
    assert normalize_title(a) != normalize_title(b)


def test_company_legal_suffixes_are_ignored() -> None:
    assert normalize_company("Example Corp Pvt. Ltd.") == normalize_company("example")
    assert normalize_company("Example Technologies India") == "example"


def test_fingerprint_uses_company_title_and_locations() -> None:
    base = fingerprint(posting())
    assert fingerprint(posting(source="lever", external_id="x", apply_url="https://l/x")) == base
    assert fingerprint(posting(title="Sr. Software Engineer - Backend")) == base
    assert fingerprint(posting(company="Example Corp Pvt Ltd")) == base
    assert fingerprint(posting(locations=("Hyderabad, India",))) != base
    assert fingerprint(posting(title="Staff Software Engineer, Backend")) != base
    assert fingerprint(posting(company="Other Corp")) != base
    assert len(base) == 64


def test_location_order_does_not_matter() -> None:
    two = ("Bengaluru, India", "Hyderabad, India")
    assert fingerprint(posting(locations=two)) == fingerprint(posting(locations=two[::-1]))


# --- store -------------------------------------------------------------------------


def test_one_posting_seen_on_two_sources(clean: Engine) -> None:
    with Session(clean) as s:
        s.add(Company(name="Example Corp", ats="greenhouse", board_slug="example"))
        s.commit()
    greenhouse = posting(description_text="Short.", work_mode="unknown")
    lever = posting(
        source="lever",
        external_id="abc",
        apply_url="https://jobs.example.com/abc",
        description_text="A much longer description of the same job.",
        work_mode="hybrid",
        experience_min=3,
        experience_max=5,
        posted_at=datetime(2026, 12, 1, tzinfo=UTC),
    )

    report = store_postings(clean, [greenhouse, lever])

    assert (report.postings, report.new, report.listings) == (1, 1, 2)
    assert counts(clean) == (1, 2)
    with Session(clean) as s:
        stored = s.scalars(select(Posting)).one()
        assert {(ps.source, ps.external_id) for ps in stored.sources} == {
            ("greenhouse", "1"),
            ("lever", "abc"),
        }
        assert stored.description_text == "A much longer description of the same job."
        assert stored.work_mode == "hybrid"
        assert (stored.experience_min, stored.experience_max) == (3.0, 5.0)
        assert stored.company_id is not None  # resolved from the company name


def test_rerunning_the_same_input_adds_nothing(clean: Engine) -> None:
    batch = [posting(), posting(source="lever", external_id="abc", apply_url="https://l/abc")]
    first = store_postings(clean, batch)
    second = store_postings(clean, batch)
    assert (first.new, second.new) == (1, 0)
    assert counts(clean) == (1, 2)


def test_later_runs_merge_into_the_existing_posting(clean: Engine) -> None:
    store_postings(
        clean, [posting(description_text="A long first description.", work_mode="onsite")]
    )
    store_postings(
        clean,
        [
            posting(
                source="lever",
                external_id="abc",
                apply_url="https://l/abc",
                description_text="Short.",
                work_mode="unknown",
            )
        ],
    )
    with Session(clean) as s:
        stored = s.scalars(select(Posting)).one()
        assert stored.description_text == "A long first description."  # longer kept
        assert stored.work_mode == "onsite"  # known beats unknown
        assert stored.apply_url == "https://boards.example.com/1"  # first one kept
        assert len(stored.sources) == 2


def test_a_retitled_listing_moves_to_its_new_posting(clean: Engine) -> None:
    store_postings(clean, [posting()])
    store_postings(clean, [posting(title="Staff Software Engineer, Backend")])
    with Session(clean) as s:
        postings = s.scalars(select(Posting).order_by(Posting.id)).all()
        assert [len(p.sources) for p in postings] == [0, 1]  # old one is left for JOB-33


def test_empty_input_is_a_no_op(clean: Engine) -> None:
    assert store_postings(clean, []).postings == 0
    assert counts(clean) == (0, 0)


def test_normalize_run_twice_adds_nothing(clean: Engine) -> None:
    body = (FIXTURES / "greenhouse" / "jobs.json").read_text(encoding="utf-8")
    with Session(clean) as s:
        company = Company(name="Example Corp", ats="greenhouse", board_slug="example")
        run = Run(trigger="manual")
        s.add_all([company, run])
        s.flush()
        s.add(
            RawFetch(
                run_id=run.id,
                company_id=company.id,
                source="greenhouse",
                url="https://boards-api.greenhouse.io/v1/boards/example/jobs",
                status_code=200,
                body=body,
                body_sha256="0" * 64,
            )
        )
        s.commit()
        run_id, company_id = run.id, company.id

    first = normalize_run(clean, run_id)
    after_first = counts(clean)
    second = normalize_run(clean, run_id)

    assert first.new == first.postings == 2  # the fixture's third job has no title
    assert second.new == 0
    assert counts(clean) == after_first
    with Session(clean) as s:
        assert {p.company_id for p in s.scalars(select(Posting))} == {company_id}
        assert {ps.last_run_id for ps in s.scalars(select(PostingSource))} == {run_id}
