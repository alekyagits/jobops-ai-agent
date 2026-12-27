"""Resumes in the format of the job's country (JOB-112)."""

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

from jobops.db.models import ExperienceEntry, Posting, Profile, RoleResume
from jobops.postings.dedupe import store_postings
from jobops.postings.schema import NormalizedPosting
from jobops.profiles import ResumeDetails, load_profile, sync_profiles
from jobops.resume import build, full_resume, grade, render
from jobops.resume_style import A4, STYLES, american, city_and_state, style_for, us_phone
from jobops.role_tailoring.render import fit, render_role
from jobops.scoring.prescore import score_stale
from jobops.web.jobs import jobs_router

NOW = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
US = STYLES["us"]
IN_INDIA = [{"city": "Hyderabad", "work_modes": ["remote"]}]
IN_US = [{"city": "United States", "work_modes": ["remote"]}]
LETTER, A4_SIZE = (612, 792), (595, 842)
AUSTIN, PUNE = "Austin, TX, United States", "Pune, India"

RESUME: dict[str, Any] = {
    "header": {
        "name": "Asha Example", "email": "asha@example.com", "phone": "+1 512-555-0100",
        "location": "12 Main St, Austin, TX 78701, USA", "linkedin": "", "github": "",
        "portfolio": "", "notice_period": "60 days",
    },
    "summary": "Optimised builds for the Example Research Centre.",
    "skills": [
        {"category": "Cloud", "items": ["Terraform"]},
        {"category": "Marital status", "items": ["Single"]},
    ],
    "experience": [
        {"company": "Example Corp", "title": "Engineer", "location": "Pune",
         "start_date": "Jan 2023", "end_date": "Present",
         "bullets": ["Cut build time by 57% and organised 1,200 tests."]},
    ],
    "projects": [],
    "education": [],
    "certifications": [],
    "achievements": ["Date of birth: 1 January 2000", "Modelled 3 services."],
}  # fmt: skip


def pages(pdf: bytes) -> list[tuple[int, int]]:
    boxes = [p.mediabox for p in PdfReader(io.BytesIO(pdf)).pages]
    return [(round(b.width), round(b.height)) for b in boxes]


def read(pdf: bytes) -> str:
    return " ".join(" ".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf)).pages).split())


@pytest.mark.parametrize(
    ("job", "person", "style"),
    [
        ([AUSTIN], IN_US, US),
        ([PUNE], IN_INDIA, A4),
        ([AUSTIN], IN_INDIA, US),  # added by hand: the job decides
        ([AUSTIN, PUNE], IN_INDIA, A4),
        ([PUNE, AUSTIN], IN_US, US),
        (["Remote, Anywhere"], IN_US, US),
        ([], IN_INDIA, A4),
        ([], [], A4),
    ],
)
def test_the_job_decides_and_the_person_settles_the_rest(
    job: list[str], person: list[dict[str, Any]], style: object
) -> None:
    assert style_for(job, person) == style


@pytest.mark.parametrize(
    ("given", "shown"),
    [
        ("12 Main St, Austin, TX 78701, USA", "Austin, TX"),
        ("Austin, TX", "Austin, TX"),
        ("Austin, Texas, 78701-1234", "Austin, Texas"),
        ("Texas", "Texas"),
        ("Hyderabad, India", "Hyderabad, India"),
        ("Flat 4, 12 MG Road, Hyderabad, Telangana 500001, India", "Hyderabad, India"),
        ("", ""),
    ],
)
def test_only_city_and_state(given: str, shown: str) -> None:
    assert city_and_state(given) == shown


@pytest.mark.parametrize(
    ("given", "place", "shown"),
    [
        ("+1 512-555-0100", "", "(512) 555-0100"),
        ("5125550100", "Austin, TX", "(512) 555-0100"),
        ("512) 555-0100", "Texas", "(512) 555-0100"),
        ("+91 98765 43210", "Hyderabad, India", "+91 98765 43210"),
        ("9876543210", "Hyderabad, India", "9876543210"),
        ("+44 20 7946 0000", "", "+44 20 7946 0000"),
    ],
)
def test_us_phone_numbers(given: str, place: str, shown: str) -> None:
    assert us_phone(given, place) == shown


@pytest.mark.parametrize(
    ("given", "shown"),
    [
        ("Optimised and containerised 3 services.", "Optimized and containerized 3 services."),
        ("Analysed logs. Modelled behaviour.", "Analyzed logs. Modeled behavior."),
        ("Worked at the Example Data Centre.", "Worked at the Example Data Centre."),
        ("Ran optimise.py and /colour/labelled", "Ran optimise.py and /colour/labelled"),
        ("Promised a precise root cause analysis.", "Promised a precise root cause analysis."),
    ],
)
def test_american_spelling_leaves_names_and_code_alone(given: str, shown: str) -> None:
    assert american(given) == shown


def test_one_resume_in_both_formats() -> None:
    india, us = render_role(RESUME, 1), render_role(RESUME, 1, US)
    assert (pages(india), pages(us)) == ([A4_SIZE], [LETTER])
    before, after = read(india), read(us)
    for kept in ("60 days", "12 Main St", "+1 512-555-0100", "Optimised", "Date of birth"):
        assert kept in before and kept not in after
    assert "Marital" not in after and "Single" not in after
    for shown in (
        "Austin, TX",
        "(512) 555-0100",
        "Optimized builds for the Example Research Centre",
        "57% and organized 1,200 tests",
        "Modeled 3 services",
        "Jan 2023 - Present",
    ):
        assert shown in after


@pytest.mark.parametrize(
    ("given", "shown"),
    [("3.9", "GPA: 3.9"), ("3.9/4", "GPA: 3.9/4"), ("8.2", "GPA: 8.2"), ("85%", "85%"),
     ("85", "85"), ("CGPA: 8.2 of 10", "CGPA: 8.2 of 10"), ("First class", "First class")],
)  # fmt: skip
def test_a_grade_says_what_it_is(given: str, shown: str) -> None:
    assert grade(given) == shown


def test_the_dates_stay_beside_a_long_title() -> None:
    school = {"degree": "Bachelor", "field": "Computer Science and Engineering " * 4,
              "institution": "Example College", "location": "", "start_date": "Aug 2016",
              "end_date": "Sep 2020", "score": "3.9"}  # fmt: skip
    pdf = render_role({**RESUME, "education": [school]}, 1, US)
    text = PdfReader(io.BytesIO(pdf)).pages[0].extract_text(extraction_mode="layout")
    assert "GPA: 3.9" in text
    # on the first line of the title, not on a line below it
    [line] = [x for x in text.splitlines() if "Aug 2016 - Sep 2020" in x]
    assert "Computer Science" in line


def test_a_us_resume_has_its_own_order() -> None:
    project = {"name": "Homelab", "tech": ["k3s"], "link": "", "bullets": ["Runs 3 services."]}
    school = {
        "degree": "M.S.",
        "field": "Computer Science",
        "institution": "Example University",
        "location": "",
        "start_date": "Aug 2021",
        "end_date": "May 2023",
        "score": "GPA: 3.9",
    }
    paper = {"name": "Example Associate", "issuer": "Example Org", "date": "", "credential_id": ""}
    full = {**RESUME, "projects": [project], "education": [school],
            "certifications": [paper, {**paper, "name": "Example Expert"}]}  # fmt: skip
    us, india = read(render_role(full, 1, US)), read(render_role(full, 1))
    parts = ("Summary", "Experience", "Projects", "Skills", "Certifications", "Education")
    assert sorted(parts, key=us.index) == list(parts)
    assert india.index("Skills") < india.index("Experience")
    # the title is the person's own, right under the name
    assert us.startswith("Asha Example Engineer") and "Engineer | Example Corp" in us
    assert "Example Associate, Example Org | Example Expert, Example Org" in us
    assert "M.S., Computer Science | Example University | GPA: 3.9" in us


def test_nothing_in_a_us_resume_acts_as_markup() -> None:
    odd = {**RESUME, "summary": "Cut *cost* by 5% #pagebreak() $x$ @me <end>"}
    assert "Cut *cost* by 5% #pagebreak() $x$ @me <end>" in read(render_role(odd, 1, US))


def test_letter_pages_are_filled_too() -> None:
    long = {**RESUME, "experience": [{**RESUME["experience"][0],
            "bullets": RESUME["experience"][0]["bullets"] * 60}]}  # fmt: skip
    fitted = fit(long, 2, US)
    assert pages(fitted.pdf) == [LETTER, LETTER] and 0.9 <= fitted.last_page <= 1


def test_a_resume_from_the_bank_follows_the_country() -> None:
    bank = [ExperienceEntry(entry_id="r", kind="role", text="Engineer", skills=[],
                            details={"company": "Example Corp", "start": "2023-01"})]  # fmt: skip
    details = ResumeDetails(phone="512-555-0100", location="Austin, TX 78701")
    lines = {"r": ["Organised 3 teams.", "Nationality: Indian"]}
    us = render(build("Asha Example", details, bank, lines, [], style=US))
    assert pages(us) == [LETTER]
    text = read(us)
    assert "Austin, TX | (512) 555-0100" in text and "Organized 3 teams." in text
    assert "78701" not in text and "Nationality" not in text
    assert pages(render(full_resume(load_profile(EXAMPLE)))) == [A4_SIZE]


@pytest.fixture
def saved(engine: Engine) -> Iterator[Engine]:
    """A saved resume for a job in Austin and one for a job in Pune."""

    def wipe() -> None:
        with Session(engine) as s:
            for table in (RoleResume, Posting, Profile):
                s.execute(delete(table))
            s.commit()

    wipe()
    sync_profiles(engine, [EXAMPLE])
    jobs = [
        NormalizedPosting(source="greenhouse", external_id=place, company=f"Example {place[:4]}",
                          title="DevOps Engineer", locations=(place,), posted_at=NOW,
                          apply_url=f"https://boards.example.com/{place[:4]}",
                          description_text="Kubernetes.")
        for place in (AUSTIN, PUNE)
    ]  # fmt: skip
    store_postings(engine, jobs)
    score_stale(engine, now=NOW)
    extras = {"match_report": {"keyword_coverage_percent": 60}}
    with Session(engine) as s:
        me = s.scalars(select(Profile.id)).one()
        for job in s.scalars(select(Posting.id)):
            s.add(RoleResume(profile_id=me, posting_id=job, role="devops", status="ok",
                             resume=RESUME, extras=extras, pages=1, agent="test", model="test",
                             created_at=NOW))  # fmt: skip
        s.commit()
    yield engine
    wipe()


def test_the_page_and_the_pdf_of_a_us_job(saved: Engine) -> None:
    app = FastAPI()
    app.include_router(jobs_router(saved, clock=lambda: NOW))
    client = TestClient(app, base_url="http://127.0.0.1")
    with Session(saved) as s:
        ids = {places[0]: i for i, places in s.execute(select(Posting.id, Posting.locations))}
    for place, size in ((AUSTIN, LETTER), (PUNE, A4_SIZE)):
        pdf = client.get(f"/jobs/{ids[place]}/role-resume.pdf?profile=example")
        assert pages(pdf.content) == [size]
        page = client.get(f"/jobs/{ids[place]}?profile=example").text
        assert ("US format" in page, "Indian format" in page) == (size == LETTER, size == A4_SIZE)
    # the country that was chosen for a resume decides, and stays with it
    with Session(saved) as s:
        s.execute(update(RoleResume).where(RoleResume.posting_id == ids[PUNE]).values(region="us"))
        s.commit()
    pdf = client.get(f"/jobs/{ids[PUNE]}/role-resume.pdf?profile=example")
    assert pages(pdf.content) == [LETTER]
    assert client.get("/resumes?profile=example").text.count("US format") == 2
