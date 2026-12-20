"""The skills each job can be searched by: the table ``job_skills`` (JOB-83).

``posting.skills`` holds the scored skills, which the match score compares with a profile.
``job_skills`` holds those and the search-only ones, one row per job and skill, so adding a
tool to the search never moves a score. ``store_postings`` keeps it up to date.

    python -m jobops.postings.job_skills backfill             # once, and after editing skills.yaml
    python -m jobops.postings.job_skills backfill --dry-run   # only print the summary
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Collection
from dataclasses import dataclass

from sqlalchemy import Engine, delete, insert, select
from sqlalchemy.orm import Session

from jobops.db.models import JobSkill, Posting
from jobops.postings.skills import default_index, search_skills

#: Jobs read and written at a time; descriptions are long.
BATCH = 500


@dataclass(frozen=True)
class BackfillReport:
    jobs: int
    without: int  # jobs no skill was found in
    counts: Counter[str]  # skill -> jobs


def index_jobs(s: Session, posting_ids: Collection[int], dry_run: bool = False) -> BackfillReport:
    """Replace the searchable skills of these jobs, read from their stored text. No commit."""
    counts: Counter[str] = Counter()
    jobs = without = 0
    ids = sorted(posting_ids)
    for start in range(0, len(ids), BATCH):
        chunk = ids[start : start + BATCH]
        found = {
            pid: search_skills(title, text)
            for pid, title, text in s.execute(
                select(Posting.id, Posting.title, Posting.description_text).where(
                    Posting.id.in_(chunk)
                )
            )
        }
        jobs += len(found)
        without += sum(not skills for skills in found.values())
        for skills in found.values():
            counts.update(skills)
        if dry_run:
            continue
        s.execute(delete(JobSkill).where(JobSkill.job_id.in_(chunk)))
        rows = [
            {"job_id": pid, "skill": skill} for pid, skills in found.items() for skill in skills
        ]
        if rows:
            s.execute(insert(JobSkill), rows)
    return BackfillReport(jobs, without, counts)


def named_skills(engine: Engine, posting_ids: Collection[int]) -> dict[int, tuple[str, ...]]:
    """The skills of these jobs for people to read: tools by name, then ways of working."""
    with Session(engine) as s:
        rows = s.execute(
            select(JobSkill.job_id, JobSkill.skill).where(JobSkill.job_id.in_(posting_ids))
        )
        found: dict[int, list[str]] = {}
        for job_id, skill in rows:
            found.setdefault(job_id, []).append(skill)
    index = default_index()
    broad = {s.name for s in (*index.skills, *index.search_only) if s.category == "Practice"}
    return {
        job_id: tuple(sorted(skills, key=lambda name: (name in broad, name.casefold())))
        for job_id, skills in found.items()
    }


def backfill(engine: Engine, dry_run: bool = False) -> BackfillReport:
    """Index every stored job, in one transaction. Safe to repeat."""
    with Session(engine) as s:
        report = index_jobs(s, s.scalars(select(Posting.id)).all(), dry_run)
        s.commit()
    return report


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(prog="python -m jobops.postings.job_skills", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)
    bf = sub.add_parser("backfill", help="index every stored job")
    bf.add_argument("--dry-run", action="store_true", help="write nothing")
    a = p.parse_args(argv)

    from jobops.db import make_engine

    engine = make_engine()
    try:
        report = backfill(engine, a.dry_run)
    finally:
        engine.dispose()
    print(f"{report.jobs} jobs processed{' (dry run, nothing written)' if a.dry_run else ''}")
    print(f"{report.without} jobs with no skills")
    print("top 20 skills:")
    for skill, n in report.counts.most_common(20):
        print(f"  {n:5}  {skill}")


if __name__ == "__main__":
    main()
