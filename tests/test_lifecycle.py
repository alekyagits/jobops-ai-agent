"""Posting lifecycle (JOB-33): new, updated, reposted, closed after 2 missed runs."""

from __future__ import annotations

from collections.abc import Iterable

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops.db.models import Company, Posting, PostingSource, Run
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.postings.lifecycle import close_missing

COMPANY = "Example Corp"


def job(
    external_id: str = "1", source: str = "greenhouse", **overrides: object
) -> NormalizedPosting:
    fields: dict[str, object] = {
        "source": source,
        "external_id": external_id,
        "company": COMPANY,
        "title": "Site Reliability Engineer",
        "locations": ("Bengaluru, India",),
        "apply_url": f"https://jobs.example.com/{source}/{external_id}",
        "description_text": "Run Kubernetes.",
    }
    fields.update(overrides)
    return NormalizedPosting.model_validate(fields)


@pytest.fixture
def clean(engine: Engine) -> Engine:
    with Session(engine) as s:
        s.execute(delete(Posting))
        s.execute(delete(Run))
        s.execute(delete(Company))
        s.add(Company(name=COMPANY, ats="greenhouse", board_slug="example"))
        s.commit()
    return engine


def run(
    engine: Engine,
    postings: Iterable[NormalizedPosting],
    checked: dict[str, set[str]] | None = None,
) -> int:
    """One pipeline run: store what was found, then close what is gone.

    By default every source that is asked about answers for the company.
    """
    with Session(engine) as s:
        r = Run(trigger="manual")
        s.add(r)
        s.commit()
        run_id = r.id
    store_postings(engine, postings, run_id)
    if checked is None:
        checked = {"greenhouse": {COMPANY}, "lever": {COMPANY}}
    close_missing(engine, run_id, checked)
    return run_id


def status(engine: Engine, title: str = "Site Reliability Engineer") -> str:
    with Session(engine) as s:
        return s.scalars(select(Posting.status).where(Posting.title == title)).one()


def test_first_sighting_is_new_and_stays_new_while_unchanged(clean: Engine) -> None:
    run(clean, [job()])
    assert status(clean) == "new"
    run(clean, [job()])
    assert status(clean) == "new"


def test_changed_content_is_updated(clean: Engine) -> None:
    run(clean, [job()])
    run(clean, [job(description_text="Run Kubernetes and Terraform at scale.")])
    assert status(clean) == "updated"


def test_a_shorter_copy_elsewhere_is_not_an_update(clean: Engine) -> None:
    run(clean, [job(description_text="A long and detailed description.")])
    run(
        clean,
        [
            job(description_text="A long and detailed description."),
            job("x", "lever", description_text="Short."),
        ],
    )
    assert status(clean) == "new"  # merged content did not change; a new source is not a repost


def test_closed_after_two_consecutive_missed_runs(clean: Engine) -> None:
    run(clean, [job()])
    run(clean, [])  # board answered without it: miss 1
    assert status(clean) == "new"
    run(clean, [])  # miss 2
    assert status(clean) == "closed"
    with Session(clean) as s:
        assert s.scalars(select(Posting.closed_at)).one() is not None


def test_seeing_it_again_resets_the_misses(clean: Engine) -> None:
    run(clean, [job()])
    run(clean, [])
    run(clean, [job()])
    run(clean, [])
    assert status(clean) != "closed"


def test_a_failed_source_does_not_count_as_missing(clean: Engine) -> None:
    run(clean, [job()])
    for _ in range(3):  # Greenhouse fails for the company every time
        run(clean, [], checked={"greenhouse": set()})
    assert status(clean) == "new"
    with Session(clean) as s:
        assert s.scalars(select(PostingSource.missed_runs)).one() == 0


def test_other_companies_runs_do_not_count(clean: Engine) -> None:
    run(clean, [job()])
    for _ in range(3):
        run(clean, [], checked={"greenhouse": {"Another Company"}})
    assert status(clean) == "new"


def test_open_while_any_source_still_lists_it(clean: Engine) -> None:
    run(clean, [job(), job("x", "lever")])
    run(clean, [job("x", "lever")])
    run(clean, [job("x", "lever")])
    assert status(clean) != "closed"
    run(clean, [])
    run(clean, [])
    assert status(clean) == "closed"


def test_closed_then_back_is_reposted(clean: Engine) -> None:
    run(clean, [job()])
    run(clean, [])
    run(clean, [])
    assert status(clean) == "closed"
    run(clean, [job()])
    assert status(clean) == "reposted"
    with Session(clean) as s:
        assert s.scalars(select(Posting.closed_at)).one() is None


def test_new_id_on_the_same_source_is_reposted(clean: Engine) -> None:
    run(clean, [job("1")])
    run(clean, [job("2")])  # same job, new requisition id
    assert status(clean) == "reposted"


def test_renamed_job_closes_the_old_posting(clean: Engine) -> None:
    run(clean, [job()])
    run(clean, [job(title="Senior Site Reliability Engineer")])
    assert status(clean) == "closed"  # its only listing moved to the new title
    assert status(clean, "Senior Site Reliability Engineer") == "new"


def test_switched_off_company_is_closed(clean: Engine) -> None:
    run(clean, [job()])
    with Session(clean) as s:
        s.scalars(select(Company)).one().watchlist = False
        s.commit()
    run(clean, [], checked={})
    assert status(clean) == "closed"


def test_close_reports_per_source(clean: Engine) -> None:
    run(clean, [job(), job("x", "lever")])
    run(clean, [])
    with Session(clean) as s:
        r = Run(trigger="manual")
        s.add(r)
        s.commit()
        run_id = r.id
    closed = close_missing(clean, run_id, {"greenhouse": {COMPANY}, "lever": {COMPANY}})
    assert closed == {"greenhouse": 1, "lever": 1}
