"""Tailored resumes (JOB-51): nothing is saved unless every line traces to the bank."""

from __future__ import annotations

import copy
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.orm import Session

from jobops.db.models import Posting, Profile, TailoredOutput
from jobops.llm import Author, ResultRejected, UnknownTask, make_backend
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.retention import purge
from jobops.tailoring import TailorJob

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
AUTHOR = Author("test-agent", "test-model")


def line(text: str, *bank_ids: str) -> dict[str, Any]:
    return {"text": text, "bank_ids": list(bank_ids)}


def section(entry_id: str, *bullets: dict[str, Any]) -> dict[str, Any]:
    return {"entry_id": entry_id, "bullets": list(bullets)}


GOOD: dict[str, Any] = {
    "summary": [line("Automates builds and runs Kubernetes.", "b-acme-ci", "b-homelab-k8s")],
    "sections": [
        {
            "entry_id": "role-acme-intern",
            "bullets": [
                line("Cut CI time by 57%, from 14 to 6 minutes.", "b-acme-ci"),
                line("Built a Python API used by 3 teams.", "b-acme-api", "s-python"),
            ],
        },
        {
            "entry_id": "proj-homelab",
            "bullets": [line("Ran a 3-node k3s cluster with Terraform.", "b-homelab-k8s")],
        },
    ],
    "skills": [
        line("k8s", "s-kubernetes"),
        line("Argo CD", "b-homelab-k8s"),
        line("python", "s-python"),
    ],
    "notes": [line("The job asks for 5 years; stress the cluster work.", "proj-homelab")],
}


@pytest.fixture
def db(engine: Engine) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            for table in (TailoredOutput, Posting, Profile):
                s.execute(delete(table))
            s.commit()

    wipe()
    sync_profiles(engine, [EXAMPLE])
    store_postings(
        engine,
        [
            NormalizedPosting(
                source="greenhouse",
                external_id="1",
                company="Example Corp",
                title="Site Reliability Engineer",
                locations=("Hyderabad, India",),
                apply_url="https://boards.example.com/1",
                description_text="Run Kubernetes.",
            )
        ],
    )
    yield engine
    wipe()


def posting_id(engine: Engine) -> str:
    with Session(engine) as s:
        return str(s.scalars(select(Posting.id)).one())


def submit(engine: Engine, result: dict[str, Any], key: str | None = None) -> None:
    job = TailorJob(engine, "example", clock=lambda: NOW)
    make_backend([job]).accept("tailor", key or posting_id(engine), result, AUTHOR)


def saved(engine: Engine) -> int:
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(TailoredOutput)) or 0


def test_a_traced_result_is_stored_with_its_ids(db: Engine) -> None:
    submit(db, GOOD)
    with Session(db) as s:
        row = s.scalars(select(TailoredOutput)).one()
        assert row.content == GOOD
        assert row.bank_ids == [
            "b-acme-api",
            "b-acme-ci",
            "b-homelab-k8s",
            "proj-homelab",
            "role-acme-intern",
            "s-kubernetes",
            "s-python",
        ]
        assert (row.pdf_path, row.agent, row.model) == (None, "test-agent", "test-model")
        assert row.created_at == NOW


def first_bullet(value: dict[str, Any]) -> Callable[[dict[str, Any]], None]:
    def change(result: dict[str, Any]) -> None:
        result["sections"][0]["bullets"][0] = value

    return change


def replace(field: str, value: object) -> Callable[[dict[str, Any]], None]:
    def change(result: dict[str, Any]) -> None:
        result[field] = value

    return change


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (first_bullet(line("Led a team.")), "sections.0.bullets.0.bank_ids"),
        (first_bullet({"text": "Led a team."}), "sections.0.bullets.0.bank_ids"),
        (first_bullet(line("Led a team.", "b-made-up")), "not in the experience bank: b-made-up"),
        (first_bullet(line("Led it.", "b-acme-ci", "b-x")), "not in the experience bank: b-x"),
        (first_bullet(line("Ran a cluster.", "b-homelab-k8s")), "not part of 'role-acme-intern'"),
        (first_bullet(line("Wrote Python.", "s-python")), "names no entry of 'role-acme-intern'"),
        (first_bullet(line("Cut CI time by 75%.", "b-acme-ci")), "numbers not in its entries: 75%"),
        (first_bullet(line("Cut CI time by 14%.", "b-acme-ci")), "numbers not in its entries: 14%"),
        (first_bullet(line("Served 1,200 users.", "b-acme-api")), "its entries: 1,200"),
        (replace("summary", [line("Has 3 years of Go.", "s-python")]), "summary.0: numbers"),
        (replace("summary", [line("Great.", "nope")]), "summary.0: not in the experience bank"),
        (replace("skills", [line("Go", "s-python")]), "do not name the skill 'Go'"),
        (replace("skills", [line("Rust", "nope")]), "skills.0: not in the experience bank"),
        (replace("notes", [line("Stress Go.", "nope")]), "notes.0: not in the experience bank"),
        (replace("sections", [section("nope")]), "not a role or project"),
        (replace("sections", [section("s-python")]), "not a role or project"),
        (replace("sections", GOOD["sections"][:1] * 2), "has a section already"),
        (replace("employer", "Example Corp"), "employer"),
    ],
)
def test_one_bad_line_rejects_everything(
    db: Engine, change: Callable[[dict[str, Any]], None], problem: str
) -> None:
    result = copy.deepcopy(GOOD)
    change(result)
    with pytest.raises(ResultRejected, match="result rejected") as rejected:
        submit(db, result)
    assert problem in str(rejected.value)
    assert saved(db) == 0


def test_every_problem_is_reported_at_once(db: Engine) -> None:
    result = copy.deepcopy(GOOD)
    result["summary"] = [line("Great.", "x1")]
    result["skills"] = [line("Go", "s-python")]
    with pytest.raises(ResultRejected) as rejected:
        submit(db, result)
    assert len(rejected.value.problems) == 2


def test_another_profiles_entries_do_not_count(db: Engine, tmp_path: Path) -> None:
    text = EXAMPLE.read_text(encoding="utf-8")
    other = tmp_path / "other.yaml"
    other.write_text(
        text.replace("id: example", "id: other").replace("b-acme-ci", "b-other-ci"),
        encoding="utf-8",
    )
    sync_profiles(db, [other])
    result = copy.deepcopy(GOOD)
    first_bullet(line("Cut CI time.", "b-other-ci"))(result)
    with pytest.raises(ResultRejected, match="not in the experience bank: b-other-ci"):
        submit(db, result)


def test_line_breaks_cannot_hide_a_second_line(db: Engine) -> None:
    result = copy.deepcopy(GOOD)
    first_bullet(line("Cut CI time.\n\nAlso faster.", "b-acme-ci"))(result)
    submit(db, result)
    with Session(db) as s:
        content = s.scalars(select(TailoredOutput.content)).one()
    assert content["sections"][0]["bullets"][0]["text"] == "Cut CI time. Also faster."


def test_a_new_version_replaces_the_old_one_and_its_pdf(db: Engine) -> None:
    submit(db, GOOD)
    with Session(db) as s:
        s.execute(update(TailoredOutput).values(pdf_path="old.pdf"))
        s.commit()
    submit(db, {**GOOD, "summary": []})
    assert saved(db) == 1
    with Session(db) as s:
        row = s.scalars(select(TailoredOutput)).one()
        assert (row.content["summary"], row.pdf_path) == ([], None)


def test_a_rejected_version_keeps_the_old_one(db: Engine) -> None:
    submit(db, GOOD)
    with pytest.raises(ResultRejected):
        submit(db, {**GOOD, "summary": [line("Great.", "nope")]})
    with Session(db) as s:
        assert s.scalars(select(TailoredOutput.content)).one() == GOOD


def test_unknown_or_closed_postings(db: Engine) -> None:
    with pytest.raises(UnknownTask):
        submit(db, GOOD, key="999999")
    with Session(db) as s:
        s.execute(update(Posting).values(status="closed"))
        s.commit()
    with pytest.raises(UnknownTask):
        submit(db, GOOD)


def test_the_task_has_the_job_and_the_bank(db: Engine) -> None:
    backend = make_backend([TailorJob(db, "example")])
    task = backend.task("tailor", posting_id(db))
    assert task.context["posting"]["title"] == "Site Reliability Engineer"
    assert {"b-acme-ci", "s-python"} <= {e["id"] for e in task.context["experience_bank"]}
    assert "Acme" not in str(task.context)  # employers are added later, not by the model
    assert backend.pending("tailor", 5) == []


def test_a_posting_with_a_resume_is_kept(db: Engine) -> None:
    submit(db, GOOD)
    with Session(db) as s:
        s.execute(update(Posting).values(status="closed", closed_at=NOW - timedelta(days=60)))
        s.commit()
    report = purge(db, days=14, now=NOW)
    assert (report.postings, report.kept_tracked) == (0, 1)
