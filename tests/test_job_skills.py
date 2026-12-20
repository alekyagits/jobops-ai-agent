"""The skills a job can be searched by (JOB-83): kept on saving, filled by the backfill."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops.db.models import JobSkill, Posting
from jobops.postings import from_source
from jobops.postings.dedupe import store_postings
from jobops.postings.job_skills import backfill, main
from jobops.postings.schema import NormalizedPosting
from jobops.sources.base import SourcePosting


@pytest.fixture(autouse=True)
def _clean(engine: Engine) -> Iterator[None]:  # pyright: ignore[reportUnusedFunction]
    def clear() -> None:
        with Session(engine) as s:
            s.execute(delete(Posting))
            s.commit()

    clear()
    yield
    clear()


def job(text: str, number: int = 1) -> NormalizedPosting:
    return from_source(
        SourcePosting(
            source="lever",
            external_id=str(number),
            title=f"Engineer {number}",
            company="Example Corp",
            url=f"https://jobs.example.com/{number}",
            description_html=f"<p>{text}</p>",
        )
    )


def stored(engine: Engine) -> list[str]:
    with Session(engine) as s:
        return sorted(s.scalars(select(JobSkill.skill)))


def test_saving_and_updating_a_job_keeps_its_skills(engine: Engine) -> None:
    store_postings(engine, [job("Terraform on EKS.")])
    assert stored(engine) == ["Amazon EKS", "Kubernetes", "Terraform"]
    with Session(engine) as s:  # the scored skills are as before
        assert s.scalars(select(Posting.skills)).one() == ["Kubernetes", "Terraform"]

    store_postings(engine, [job("Splunk, Ansible and a much longer text than it had.")])
    assert stored(engine) == ["Ansible", "Splunk"]


def test_deleting_a_job_deletes_its_skills(engine: Engine) -> None:
    store_postings(engine, [job("Terraform")])
    with Session(engine) as s:
        s.execute(delete(Posting))
        s.commit()
    assert stored(engine) == []


def test_backfill_counts_and_can_be_repeated(engine: Engine) -> None:
    store_postings(engine, [job("Kafka", 1), job("Kafka and S3", 2), job("Kindness", 3)])
    with Session(engine) as s:
        s.execute(delete(JobSkill))
        s.commit()

    dry = backfill(engine, dry_run=True)
    assert stored(engine) == []
    assert (dry.jobs, dry.without, dict(dry.counts)) == (3, 1, {"Kafka": 2, "Amazon S3": 1})
    for _ in range(2):
        assert backfill(engine) == dry
        assert stored(engine) == ["Amazon S3", "Kafka", "Kafka"]


def test_the_command_prints_a_summary(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store_postings(engine, [job("Kafka", 1), job("Kindness", 2)])
    monkeypatch.setattr("jobops.db.make_engine", lambda: engine)
    main(["backfill", "--dry-run"])
    out = capsys.readouterr().out
    assert "2 jobs processed (dry run" in out
    assert "1 jobs with no skills" in out
    assert "1  Kafka" in out
