"""Role-based tailoring (JOB-71): prompts, inputs, answer checks, guards, PDF and card."""

from __future__ import annotations

import copy
import io
import json
import logging
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml
from docx import Document
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.orm import Session

from jobops.db.models import BaseResume, ExperienceEntry, Posting, Profile, RoleResume
from jobops.llm import Author, ResultRejected, UnknownTask, make_backend
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import Certification, ProfileError, load_profile, sync_profiles
from jobops.role_tailoring.guards import Locked, guard
from jobops.role_tailoring.inputs import docx_text, strip_contacts, user_message
from jobops.role_tailoring.job import RoleAnswer, RoleTailorJob, task_key
from jobops.role_tailoring.matches import find_matches, left_out
from jobops.role_tailoring.prompts import (
    FILES,
    ROLES,
    MissingPrompt,
    UnknownRole,
    guess_role,
    instructions,
    output_schema,
    role_of,
)
from jobops.role_tailoring.render import (
    MIN_FILL,
    fit,
    layout,
    page_count,
    render_role,
    with_place,
)
from jobops.role_tailoring.result import OutputInvalid, parse_output, strip_fences
from jobops.scoring.prescore import score_stale
from jobops.tailor_requests import request
from jobops.web.jobs import jobs_router

ROOT = Path(__file__).parents[1]
EXAMPLE = ROOT / "profiles" / "example.yaml"
FIXTURES = ROOT / "tests" / "fixtures" / "role_tailoring"
NOW = datetime(2026, 12, 18, 9, 0, tzinfo=UTC)
AUTHOR = Author("test-agent", "test-model")

#: A base resume as a person writes one: contact details at the top, facts below.
BASE_LINES = [
    "Asha Example",
    "asha@example.com | +91 00000 00000 | linkedin.com/in/example | Hyderabad",
    "Summary",
    "Engineer who automates builds and runs Kubernetes.",
    "Experience",
    "Software Engineering Intern, Acme Widgets (fictional), Jan 2025 - Jun 2025",
    "Cut CI time from 14 to 6 minutes by caching dependencies and splitting test jobs.",
    "Built a FastAPI service for internal inventory lookups used by 3 teams.",
    "Projects",
    "Homelab Kubernetes cluster: a 3-node k3s cluster with Terraform, Argo CD and Prometheus.",
    "Skills",
    "Python, GitLab CI, Docker, Kubernetes, Terraform, PostgreSQL",
]


def answer() -> dict[str, Any]:
    return json.loads((FIXTURES / "devops_answer.json").read_text(encoding="utf-8"))


def docx_bytes(lines: list[str], table: list[str] | None = None) -> bytes:
    doc = Document()
    for text in lines:
        doc.add_paragraph(text)
    if table:
        row = doc.add_table(rows=1, cols=len(table)).rows[0]
        for cell, text in zip(row.cells, table, strict=True):
            cell.text = text
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()


# --- prompts ----------------------------------------------------------------------------


def test_each_role_has_its_prompt_file_word_for_word() -> None:
    for role in ROLES:
        text = (FIXTURES / "prompts" / FILES[role]).read_text(encoding="utf-8")
        assert instructions(role) == text
    assert output_schema()["properties"]["role"]["enum"] == list(ROLES)


@pytest.mark.parametrize(
    ("name", "role"),
    [("devops", "devops"), ("DevOps", "devops"), ("software-engineer", "software_engineer"),
     ("Software Engineer", "software_engineer"), ("Automation Engineer", "automation_engineer")],
)  # fmt: skip
def test_roles_are_found_by_value_or_label(name: str, role: str) -> None:
    assert role_of(name) == role


@pytest.mark.parametrize("content", [None, "  \n"])
def test_a_missing_or_empty_prompt_file_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, content: str | None
) -> None:
    monkeypatch.setattr("jobops.role_tailoring.prompts.prompts_dir", lambda: tmp_path)
    if content is not None:
        (tmp_path / "devops.md").write_text(content, encoding="utf-8")
    with pytest.raises(MissingPrompt, match=r"role 'devops': put devops\.md"):
        instructions("devops")


def test_role_prompts_are_never_committed() -> None:
    """Only the made-up ones under tests may be in the repository (JOB-73)."""
    ignored = (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert "/prompts/" in ignored
    assert not list((ROOT / "src").rglob("*.md"))


def test_an_unknown_role_names_the_known_ones() -> None:
    with pytest.raises(UnknownRole, match=r"no prompt for role 'AI Engineer'.*devops"):
        role_of("AI Engineer")


@pytest.mark.parametrize(
    ("title", "role"),
    [("Site Reliability Engineer", "sre"), ("Senior DBA", "dba"),
     ("Platform Engineer", "devops"), ("QA Automation Engineer", "automation_engineer"),
     ("Backend Developer", "developer"), ("Software Engineer II", "software_engineer"),
     ("Database Support Engineer", "dba"), ("Database Reliability Engineer", "dba"),
     ("Azure Database Performance Engineer", "dba"), ("PL/SQL Developer", "dba"),
     ("MySQL Administrator", "dba"),
     ("Staff Software Engineer - Infra & Database", "software_engineer"),
     ("SDET, Database Automation", "automation_engineer"),
     ("Account Executive", None)],
)  # fmt: skip
def test_the_role_is_guessed_from_the_title(title: str, role: str | None) -> None:
    assert guess_role(title) == role


# --- inputs -----------------------------------------------------------------------------


def test_docx_text_keeps_paragraphs_and_tables_in_order() -> None:
    text = docx_text(docx_bytes(["Summary", "Builds things."], ["Acme", "Jan 2025", "Acme"]))
    assert text == "Summary\nBuilds things.\nAcme | Jan 2025"


def test_contact_details_never_reach_the_model() -> None:
    text = strip_contacts("\n".join([*BASE_LINES, "B.Tech 2021 - 2025"]), "Asha Example")
    for private in ("Asha Example", "asha@example.com", "00000", "linkedin"):
        assert private not in text
    assert text.splitlines()[0] == "Hyderabad"
    assert "14 to 6 minutes" in text and "B.Tech 2021 - 2025" in text


def test_the_user_message_has_the_three_tags() -> None:
    message = user_message("BASE", "JOB", [{"id": "s-python"}])
    assert message.startswith("<base_resume>\nBASE\n</base_resume>\n\n<job_description>\nJOB\n")
    assert '<data_bank>\n[\n {\n  "id": "s-python"\n }\n]\n</data_bank>' in message
    assert message.endswith("Tailor the resume for this job. Return only the JSON object.")


# --- reading the answer -----------------------------------------------------------------


@pytest.mark.parametrize("fence", ["```json\n{}\n```", "```\n{}\n```", "  ```JSON\n{}```  ", "{}"])
def test_code_fences_are_stripped(fence: str) -> None:
    assert strip_fences(fence) == "{}"


def test_a_valid_answer_parses_from_text_or_object() -> None:
    raw = (FIXTURES / "devops_answer.json").read_text(encoding="utf-8")
    assert parse_output(f"```json\n{raw}\n```") == parse_output(answer()) == answer()


BROKEN: dict[str, tuple[str, Any]] = {
    "no warnings": ("", None),
    "unknown role": ("role", "ai_engineer"),
    "extra field": ("extra", 1),
}


@pytest.mark.parametrize(
    ("case", "problem"),
    [
        ("no warnings", "output: 'warnings' is a required property"),
        ("unknown role", "role: 'ai_engineer' is not one of"),
        ("number as name", "resume.header.name: 7 is not of type"),
        ("extra field", "Additional properties are not allowed"),
    ],
)
def test_an_answer_that_breaks_the_schema_lists_its_problems(case: str, problem: str) -> None:
    data = answer()
    if case == "no warnings":
        del data["warnings"]
    elif case == "number as name":
        data["resume"]["header"]["name"] = 7
    else:
        field, value = BROKEN[case]
        data[field] = value
    with pytest.raises(OutputInvalid) as caught:
        parse_output(data)
    assert any(p.startswith(problem) or problem in p for p in caught.value.problems)


@pytest.mark.parametrize("raw", ["not json", "[1, 2]", '{"status": "ok"'])
def test_text_that_is_not_one_object_is_refused(raw: str) -> None:
    with pytest.raises(OutputInvalid):
        parse_output(raw)


# --- guards -----------------------------------------------------------------------------


def locked() -> Locked:
    pf = load_profile(EXAMPLE)
    bank = [ExperienceEntry(**e) for e in _entries(pf)]
    return Locked(
        pf.profile.name, pf.resume, bank, strip_contacts("\n".join(BASE_LINES), pf.profile.name)
    )


def _entries(pf: Any) -> list[dict[str, Any]]:
    from jobops.profiles import entries

    return [
        {k: v for k, v in e.items() if k in {"entry_id", "kind", "parent_entry_id", "text",
                                              "skills", "metric", "details"}}
        for e in entries(pf.experience_bank)
    ]  # fmt: skip


def test_locked_fields_are_put_back_and_reported() -> None:
    data = answer()
    data["resume"]["header"]["email"] = "made-up@example.org"
    data["resume"]["education"][0]["institution"] = "Example University (fictional)"
    checked = guard(data, locked())
    assert not checked.problems
    header, [job] = data["resume"]["header"], data["resume"]["experience"]
    assert (header["name"], header["email"], header["phone"]) == (
        "Asha Example", "asha@example.com", "+91 00000 00000")  # fmt: skip
    assert header["linkedin"] == "https://www.linkedin.com/in/example"
    assert (job["company"], job["start_date"], job["end_date"]) == (
        "Acme Widgets (fictional)", "Jan 2025", "Jun 2025")  # fmt: skip
    assert data["resume"]["education"][0]["degree"] == "B.Tech, Computer Science"
    assert data["resume"]["education"][0]["field"] == ""
    assert {"header.email", "experience.0.company", "experience.0.start_date",
            "experience.0.end_date"} <= set(checked.restored)  # fmt: skip


def test_an_employer_from_nowhere_is_refused() -> None:
    data = answer()
    data["resume"]["experience"][0]["company"] = "Globex"
    assert any("'Globex' is not an employer" in p for p in guard(data, locked()).problems)


@pytest.mark.parametrize("problem", ["40%", "'Pulumi'", "'CKA'"])
def test_numbers_and_skills_must_come_from_the_sources(problem: str) -> None:
    data = answer()
    resume = data["resume"]
    if problem == "40%":
        resume["experience"][0]["bullets"].append("Saved 40% of cloud spend.")
    elif problem == "'Pulumi'":
        resume["skills"][0]["items"].append("Pulumi")
    else:
        resume["certifications"].append(
            {"name": "CKA", "issuer": "CNCF", "date": "", "credential_id": ""}
        )
    assert any(problem in p for p in guard(data, locked()).problems)


# --- PDF --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "place", "shown"),
    [
        ("Self-employed, Remote", "Remote", "Self-employed, Remote"),
        ("Example Corp, Pune, India", "pune, India", "Example Corp, Pune, India"),
        ("Example Corp", "Pune", "Example Corp, Pune"),
        ("Go Remote", "Remote", "Go Remote, Remote"),
        ("Example Corp", "", "Example Corp"),
        ("", "Pune", "Pune"),
    ],
)
def test_a_place_is_shown_once(name: str, place: str, shown: str) -> None:
    assert with_place(name, place) == shown


def test_the_pdf_has_the_resume_and_never_the_report() -> None:
    data = answer()
    guard(data, locked())
    pdf = render_role(data["resume"], 1)
    text = "".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf)).pages)
    assert page_count(pdf) == 1 and pdf == render_role(data["resume"], 1)
    for heading in ("Summary", "Skills", "Experience", "Projects", "Education"):
        assert heading in text
    assert "Cut CI time from 14 to 6 minutes" in text and "asha@example.com" in text
    for report in ("AWS", "coverage", "Have you used"):
        assert report not in text
    assert [s.title for s in layout(data["resume"]).sections] == [
        "Experience", "Projects", "Education"]  # fmt: skip


def long_resume(bullets: int) -> dict[str, Any]:
    data = answer()
    guard(data, locked())
    job = data["resume"]["experience"][0]
    job["bullets"] = [job["bullets"][0]] * bullets
    return data["resume"]


@pytest.mark.parametrize(("bullets", "pages"), [(16, 1), (30, 2), (60, 2)])
def test_the_last_page_is_filled_by_spacing_alone(bullets: int, pages: int) -> None:
    resume = long_resume(bullets)
    fitted = fit(resume, pages)
    assert (fitted.pages, page_count(fitted.pdf)) == (pages, pages)
    assert MIN_FILL <= fitted.last_page <= 1
    assert fitted.pdf == render_role(resume, pages)


def test_too_little_and_too_much_text_are_seen() -> None:
    short = fit(long_resume(2), 2)
    assert short.pages == 1 and short.last_page == 0 and short.fill < 0.5
    assert fit(long_resume(200), 2).pages > 2


def test_certifications_come_from_the_profile_and_print_last() -> None:
    data, facts = answer(), locked()
    cert = Certification(name="Example Cloud Associate", issuer="Example Org", date="2026-03")
    facts = replace(facts, details=facts.details.model_copy(update={"certifications": [cert]}))
    data["resume"]["certifications"] = [
        {"name": "CKA", "issuer": "CNCF", "date": "", "credential_id": ""}
    ]
    data["resume"]["achievements"] = ["Built a FastAPI service used by 3 teams."]
    checked = guard(data, facts)
    assert not checked.problems and "certifications" in checked.restored
    pdf = render_role(data["resume"], 1)
    text = "".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf)).pages)
    assert "CKA" not in text and "Mar 2026" in text
    assert text.index("Education") < text.index("Achievements") < text.index("Certifications")
    assert text.index("Certifications") < text.index("Example Cloud Associate")


# --- end to end -------------------------------------------------------------------------


@pytest.fixture
def profile_file(tmp_path: Path) -> Path:
    """The example profile with a DevOps base resume beside it."""
    (tmp_path / "devops.docx").write_bytes(docx_bytes(BASE_LINES))
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["base_resumes"] = {"devops": "devops.docx"}
    path = tmp_path / "example.yaml"
    text: str = yaml.safe_dump(data)  # pyright: ignore[reportUnknownMemberType]
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def db(engine: Engine, profile_file: Path) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            for table in (RoleResume, Posting, Profile):
                s.execute(delete(table))
            s.commit()

    wipe()
    sync_profiles(engine, [profile_file])
    store_postings(
        engine,
        [
            NormalizedPosting(
                source="greenhouse",
                external_id="1",
                company="Example Corp",
                title="DevOps Engineer",
                locations=("Hyderabad, India",),
                apply_url="https://boards.example.com/1",
                description_text="Build CI/CD pipelines on Kubernetes and AWS.",
                posted_at=NOW,
            )
        ],
    )
    score_stale(engine, now=NOW)
    yield engine
    wipe()
    RoleTailorJob._invalid.clear()  # pyright: ignore[reportPrivateUsage]
    RoleTailorJob._too_long.clear()  # pyright: ignore[reportPrivateUsage]
    RoleTailorJob._thin.clear()  # pyright: ignore[reportPrivateUsage]


def posting_id(engine: Engine) -> int:
    with Session(engine) as s:
        return s.scalars(select(Posting.id)).one()


def backend(engine: Engine) -> Any:
    return make_backend([RoleTailorJob(engine, "example", clock=lambda: NOW)])


def test_base_resumes_are_read_at_sync(db: Engine, profile_file: Path) -> None:
    with Session(db) as s:
        base = s.scalars(select(BaseResume)).one()
    assert (base.role, base.source_file, len(base.content_sha256)) == ("devops", "devops.docx", 64)
    assert base.text.splitlines()[0] == "Asha Example"  # stored whole; stripped when sent


def test_a_missing_base_resume_fails_the_profile_check(profile_file: Path) -> None:
    (profile_file.parent / "devops.docx").unlink()
    with pytest.raises(ProfileError) as caught:
        load_profile(profile_file)
    assert caught.value.problems == [
        f"base_resumes.devops: {profile_file.parent / 'devops.docx'} not found"
    ]


def test_a_role_without_a_base_resume_fails_before_any_model_work(db: Engine) -> None:
    with pytest.raises(UnknownTask, match=r"no base resume for role 'sre'.*make profiles"):
        backend(db).task(RoleTailorJob.kind, task_key(posting_id(db), "sre"))


def test_a_mocked_answer_becomes_a_checked_resume_pdf_and_card(
    db: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    key = task_key(posting_id(db), "devops")
    task = backend(db).task(RoleTailorJob.kind, key)
    assert task.instructions == instructions("devops")
    assert task.result_schema == output_schema()
    message = task.context["message"]
    assert "<base_resume>" in message and "Build CI/CD pipelines" in message
    for private in ("asha@example.com", "00000", "linkedin"):
        assert private not in message

    raw = (FIXTURES / "devops_answer.json").read_text(encoding="utf-8")
    with pytest.raises(ResultRejected, match=r"fills 0\.\d of 2 pages.*Add true facts"):
        backend(db).accept(RoleTailorJob.kind, key, raw, AUTHOR)
    with caplog.at_level(logging.INFO, logger="jobops.role_tailoring.job"):
        backend(db).accept(RoleTailorJob.kind, key, f"```json\n{raw}\n```", AUTHOR)
    with Session(db) as s:
        saved = s.scalars(select(RoleResume)).one()
    job = saved.resume["experience"][0]
    assert (job["company"], job["start_date"]) == ("Acme Widgets (fictional)", "Jan 2025")
    assert saved.extras["questions_for_candidate"][0]["question"].startswith("Have you used AWS")
    assert "experience.0.start_date" in saved.extras["restored"]
    assert "have no more to add" in saved.extras["warnings"][-1]  # short, but true: saved
    assert (saved.status, saved.pages, saved.model) == ("ok", 1, "test-model")
    assert any("put back experience.0.start_date" in r.getMessage() for r in caplog.records)

    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    client = TestClient(app, base_url="http://127.0.0.1")
    card = client.get(f"/jobs/{posting_id(db)}", params={"profile": "example"})
    for shown in ("DevOps resume", "keyword coverage 67%", "Have you used AWS",
                  "Possible knockouts", "role-resume.pdf"):  # fmt: skip
        assert shown in card.text
    pdf = client.get(f"/jobs/{posting_id(db)}/role-resume.pdf", params={"profile": "example"})
    assert pdf.headers["content-type"] == "application/pdf"
    assert 'filename="Asha-Example-Example-Corp-devops.pdf"' in pdf.headers["content-disposition"]
    assert page_count(pdf.content) == 1


def test_a_broken_answer_is_sent_back_once_then_logged(
    db: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    key = task_key(posting_id(db), "devops")
    backend(db).task(RoleTailorJob.kind, key)
    with pytest.raises(ResultRejected, match=r"submit it once more.*not valid JSON"):
        backend(db).accept(RoleTailorJob.kind, key, "Here is your resume!", AUTHOR)
    with caplog.at_level(logging.WARNING), pytest.raises(ResultRejected, match="after one retry"):
        backend(db).accept(RoleTailorJob.kind, key, "Here is your resume!", AUTHOR)
    assert any("raw answer: Here is your resume!" in r.getMessage() for r in caplog.records)
    with Session(db) as s:
        assert s.scalar(select(func.count()).select_from(RoleResume)) == 0


def test_a_missing_prompt_file_stops_the_task(
    db: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("jobops.role_tailoring.prompts.prompts_dir", lambda: tmp_path)
    with pytest.raises(UnknownTask, match=r"no prompt file for role 'devops'"):
        backend(db).task(RoleTailorJob.kind, task_key(posting_id(db), "devops"))


def test_a_made_up_fact_is_sent_back(db: Engine) -> None:
    key = task_key(posting_id(db), "devops")
    data = answer()
    data["resume"]["experience"][0]["bullets"].append("Cut cloud spend by 40%.")
    with pytest.raises(ResultRejected, match="40%"):
        backend(db).accept(RoleTailorJob.kind, key, data, AUTHOR)


def bank_entry(kind: str, text: str, *skills: str) -> ExperienceEntry:
    return ExperienceEntry(entry_id=f"{kind}-{text[:5]}", kind=kind, text=text, skills=list(skills),
                           details={})  # fmt: skip


def test_tools_in_both_the_job_and_the_bank_are_found() -> None:
    bank = [
        bank_entry("skill", "Example Mesh"),  # no taxonomy knows it
        bank_entry("skill", "k8s"),
        bank_entry("skill", "Jenkins"),
        bank_entry("bullet", "Ran 3 clusters on Kubernetes with example mesh."),
        bank_entry("bullet", "Wrote infrastructure as code.", "Terraform"),
    ]
    job = "SRE\nKubernetes, Terraform, Example Mesh, Ansible and Docker."
    found = find_matches(job, bank, "Built images with Docker.")
    assert {t.name: t.proof for t in found.tools} == {
        "k8s": ("bullet-Ran 3",),  # in the person's own words
        "Example Mesh": ("bullet-Ran 3",),
        "Terraform": ("bullet-Wrote",),
        "Docker": (),  # from the base resume
    }
    assert "Ansible" in found.missing and "Jenkins" not in found.missing
    resume = {**answer()["resume"], "summary": "Kubernetes and EXAMPLE MESH.", "skills": [],
              "experience": [], "projects": [], "achievements": [],
              "certifications": [{"name": "Terraform Associate"}]}  # fmt: skip
    assert left_out(resume, found) == ["Docker"]


def test_a_matching_tool_left_out_is_asked_for_once(db: Engine) -> None:
    key = task_key(posting_id(db), "devops")
    with Session(db) as s:
        me = s.scalars(select(Profile.id)).one()
        s.add(ExperienceEntry(profile_id=me, entry_id="b-mesh", kind="bullet", skills=["Istio"],
                              text="Ran Example Mesh.", details={}))  # fmt: skip
        s.execute(update(Posting).values(description_text="Kubernetes, Istio and Snowflake."))
        s.commit()
    offered = backend(db).task(RoleTailorJob.kind, key).context["matches"]
    assert {"tool": "Istio", "proof": ["b-mesh"]} in offered["in_both"]
    with pytest.raises(ResultRejected, match=r"both name these tools.*Istio \(b-mesh\)"):
        backend(db).accept(RoleTailorJob.kind, key, answer(), AUTHOR)
    backend(db).accept(RoleTailorJob.kind, key, answer(), AUTHOR)  # nobody has to step in
    with Session(db) as s:
        tools = s.scalars(select(RoleResume)).one().extras["tools"]
    assert "Kubernetes" in tools["used"]
    assert (tools["left_out"], "Snowflake" in tools["missing"]) == (["Istio"], True)
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    page = TestClient(app, base_url="http://127.0.0.1").get(f"/jobs/{posting_id(db)}").text
    assert "Also in your data, but not on this resume: Istio" in page


def test_the_picked_length_counts(db: Engine) -> None:
    job, key = posting_id(db), task_key(posting_id(db), "devops")
    with Session(db) as s:
        me = s.scalars(select(Profile.id)).one()
    assert backend(db).task(RoleTailorJob.kind, key).context["pages"] == 2
    request(db, me, job, NOW, pages=1)
    assert backend(db).task(RoleTailorJob.kind, key).context["pages"] == 1
    data = answer()
    data["resume"]["experience"][0]["bullets"] *= 25
    with pytest.raises(ResultRejected, match="rendered to 2 pages; cut to 1"):
        backend(db).accept(RoleTailorJob.kind, key, data, AUTHOR)


def test_a_resume_over_two_pages_is_sent_back_to_cut(db: Engine) -> None:
    key = task_key(posting_id(db), "devops")
    data = answer()
    bullet = data["resume"]["experience"][0]["bullets"][0]
    data["resume"]["experience"][0]["bullets"] = [bullet] * 200
    with pytest.raises(ResultRejected, match=r"rendered to \d pages; cut to 2"):
        backend(db).accept(RoleTailorJob.kind, key, copy.deepcopy(data), AUTHOR)
    with pytest.raises(ResultRejected, match=r"still .* pages after one cut"):
        backend(db).accept(RoleTailorJob.kind, key, data, AUTHOR)


def test_an_error_answer_keeps_only_its_warnings(db: Engine) -> None:
    data = answer()
    data["status"] = "error"
    data["warnings"] = ["The base resume is empty."]
    backend(db).accept(RoleTailorJob.kind, task_key(posting_id(db), "devops"), data, AUTHOR)
    with Session(db) as s:
        saved = s.scalars(select(RoleResume)).one()
    assert (saved.status, saved.resume, saved.pages) == ("error", {}, None)
    assert saved.extras["warnings"] == ["The base resume is empty."]


def test_the_answer_wrapper_takes_text_or_an_object() -> None:
    assert RoleAnswer.model_validate("```{}```").raw == "```{}```"
    assert json.loads(RoleAnswer.model_validate({"status": "ok"}).raw) == {"status": "ok"}
