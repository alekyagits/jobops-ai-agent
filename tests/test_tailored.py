"""From a tailored result to the PDF and the job card (JOB-53)."""

from __future__ import annotations

import io
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.orm import Session

from jobops.db.models import ExperienceEntry, Posting, Profile, TailoredOutput
from jobops.llm import Author
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import entries, load_profile, sync_profiles
from jobops.resume import Resume, page_count, render
from jobops.scoring.prescore import score_stale
from jobops.tailored import find_tailored
from jobops.tailoring import TailoredResult, TailorJob
from jobops.web.jobs import jobs_router

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 16, 9, 0, tzinfo=UTC)


def line(text: str, *bank_ids: str) -> dict[str, Any]:
    return {"text": text, "bank_ids": list(bank_ids)}


RESULT: dict[str, Any] = {
    "summary": [line("Automates builds and runs Kubernetes.", "b-acme-ci", "b-homelab-k8s")],
    "sections": [
        {"entry_id": "proj-homelab", "bullets": [line("Ran a 3-node cluster.", "b-homelab-k8s")]},
        {"entry_id": "role-acme-intern", "bullets": [line("Cut CI to 6 minutes.", "b-acme-ci")]},
    ],
    "skills": [line("Kubernetes", "s-kubernetes"), line("Python", "s-python")],
    "notes": [line("The job asks for <b>Go</b>, which is not in your bank.", "s-python")],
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
                company='Exämple "Corp" / 1',
                title="Site Reliability Engineer",
                locations=("Hyderabad, India",),
                apply_url="https://boards.example.com/1",
                description_text="Run Kubernetes.",
                posted_at=NOW,
            )
        ],
    )
    score_stale(engine, now=NOW)
    yield engine
    wipe()


@pytest.fixture
def client(db: Engine) -> TestClient:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    return TestClient(app, base_url="http://127.0.0.1")


def key(engine: Engine) -> int:
    with Session(engine) as s:
        return s.scalars(select(Posting.id)).one()


def tailor(engine: Engine) -> str:
    """Save RESULT; returns the job card's path."""
    job = TailorJob(engine, "example", clock=lambda: NOW)
    result = TailoredResult.model_validate(RESULT)
    job.save(str(key(engine)), result, Author("test-agent", "test-model"))
    return f"/jobs/{key(engine)}"


def printed(resume: Resume) -> set[str]:
    """Every text on the page, headings aside."""
    items = [*(i for s in resume.sections for i in s.entries), *resume.education]
    texts = {resume.name, *resume.summary, *resume.skills, *(c.text for c in resume.contact)}
    for i in items:
        texts |= {i.title, i.place, i.dates, *i.lines}
    return texts - {""}


def test_every_line_on_the_pdf_comes_from_the_result_or_the_profile(db: Engine) -> None:
    tailor(db)
    with Session(db) as s:
        profile_id = s.scalars(select(Profile.id)).one()
    found = find_tailored(db, profile_id, key(db))
    assert found and found.resume

    chosen = [t["text"] for t in (*RESULT["summary"], *RESULT["skills"])]
    chosen += [b["text"] for s in RESULT["sections"] for b in s["bullets"]]
    facts = {
        "Asha Example", "Hyderabad, India", "+91 00000 00000", "asha@example.com",
        "github.com/example", "linkedin.com/in/example",
        "Software Engineering Intern", "Acme Widgets (fictional)", "Jan 2025 - Jun 2025",
        "Homelab Kubernetes cluster",
        "B.Tech, Computer Science", "Example University (fictional)", "Aug 2021 - May 2025",
        "CGPA 8.2 of 10",
    }  # fmt: skip
    project = next(e for e in entries(load_profile(EXAMPLE).experience_bank)
                   if e["entry_id"] == "proj-homelab")  # fmt: skip
    extra = printed(found.resume) - facts - set(chosen)
    assert all(text in (project["details"].get("url") or "") for text in extra)
    assert set(chosen) <= printed(found.resume)


def test_the_pdf_opens_in_the_browser(db: Engine, client: TestClient) -> None:
    path = tailor(db)
    answer = client.get(f"{path}/resume.pdf?profile=example")
    assert answer.status_code == 200
    assert answer.headers["content-type"] == "application/pdf"
    assert answer.headers["cache-control"] == "no-store"
    assert answer.headers["content-disposition"] == (
        'inline; filename="Asha-Example-Example-Corp-1.pdf"'
    )
    pages = PdfReader(io.BytesIO(answer.content)).pages
    text = " ".join(pages[0].extract_text().split())
    order = ["Summary", "Automates", "Experience", "Cut CI to 6", "Projects", "Ran a 3-node"]
    assert [text.index(part) for part in order] == sorted(text.index(part) for part in order)
    assert "not in your bank" not in text  # the notes are not for the employer


def test_the_card_has_the_pdf_the_notes_and_the_sources(db: Engine, client: TestClient) -> None:
    card = f"/jobs/{key(db)}"
    assert f"/tailor {key(db)}</code>" in client.get(card).text
    tailor(db)
    html = client.get(card).text
    assert f'href="{card}/resume.pdf?profile=example"' in html
    assert "asks for &lt;b&gt;Go&lt;/b&gt;" in html
    assert "Bank: Cut CI time from 14 to 6 minutes" in html
    assert "Not in your profile yet" not in html


def test_missing_details_show_on_the_card(db: Engine, client: TestClient) -> None:
    path = tailor(db)
    with Session(db) as s:
        s.execute(update(Profile).values(resume={}))
        s.commit()
    assert "not on the PDF: email, phone, education" in client.get(path).text
    assert client.get(f"{path}/resume.pdf").status_code == 200


@pytest.mark.parametrize("change", ["remove", "reword"])
def test_no_pdf_once_the_bank_no_longer_supports_a_line(
    db: Engine, client: TestClient, change: str
) -> None:
    path = tailor(db)
    with Session(db) as s:
        if change == "remove":
            s.execute(delete(ExperienceEntry).where(ExperienceEntry.entry_id == "b-acme-ci"))
        else:
            s.execute(
                update(ExperienceEntry)
                .where(ExperienceEntry.entry_id == "b-acme-ci")
                .values(text="Cut CI time.", metric=None)
            )
        s.commit()
    answer = client.get(f"{path}/resume.pdf")
    assert answer.status_code == 409 and "tailor it again" in answer.text
    html = client.get(path).text
    assert "no longer matches" in html and "resume.pdf" not in html


def test_unknown_resumes_and_other_hosts(db: Engine, client: TestClient) -> None:
    for path in (f"/jobs/{key(db)}", "/jobs/999999", "/jobs/x"):
        assert client.get(f"{path}/resume.pdf").status_code == 404
    path = tailor(db)
    assert client.get(f"{path}/resume.pdf?profile=nobody").status_code == 404
    outside = client.get(f"{path}/resume.pdf", headers={"Host": "jobs.example.com"})
    assert outside.status_code == 421


def test_pages_are_counted() -> None:
    for lines in (1, 90, 200):
        pdf = render(Resume("Asha", (), tuple(["A long line. " * 12] * lines), (), (), ()))
        assert page_count(pdf) == len(PdfReader(io.BytesIO(pdf)).pages)
