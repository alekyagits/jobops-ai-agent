"""Who may take a US job: found in the posting, shown, and used in the scores (JOB-113)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.orm import Session

from jobops.db.models import AgentScore, BaseResume, Posting, Prescore, Profile
from jobops.llm import Author, make_backend
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.postings.work_rules import LONGEST_QUOTE, closed_to_visas, find_rules, job_rules
from jobops.profiles import sync_profiles
from jobops.role_tailoring.job import RoleTailorJob
from jobops.scoring.agent import ScoreJob
from jobops.scoring.prescore import score_stale
from jobops.scoring.rules import NO_VISA
from jobops.settings import get_settings
from jobops.tailoring import TailorJob
from jobops.web.jobs import jobs_router

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 26, 9, 0, tzinfo=UTC)
AUSTIN = "Austin, TX, United States"
NO_VISAS = "Visa sponsorship is not available for this role."


def names(text: str) -> list[str]:
    return [rule.name for rule in find_rules(text)]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("US citizens only.", ["citizen"]),
        ("- U.S. Citizenship", ["citizen"]),
        ("U.S. citizenship is required due to federal rules.", ["citizen"]),
        ("You must be a United States Citizen (by birth or naturalization).", ["citizen"]),
        ("US citizenship and residence in the US (required by federal rules).", ["citizen"]),
        ("A requirement for this role is to be a U.S. Citizen.", ["citizen"]),
        ("Restricted to US citizens or lawful permanent residents", ["us_person"]),
        ("Must be a U.S. Person (i.e. U.S. citizen, refugee or asylee).", ["us_person"]),
        ("Must be a US citizen or green card holder", ["us_person"]),
        ("Security clearance required.", ["clearance"]),
        ("- Active TS/SCI clearance with polygraph", ["clearance"]),
        ("Eligibility to obtain a U.S. security clearance", ["clearance"]),
        ("Active security clearance (TS/SCI preferred)", ["clearance"]),
        ("US citizenship and an active secret clearance are required", ["citizen", "clearance"]),
        ("No visa sponsorship.", ["no_sponsorship"]),
        (NO_VISAS, ["no_sponsorship"]),
        ("We are unable to sponsor or take over an employment visa.", ["no_sponsorship"]),
        ("We don\u2019t sponsor visas for this position.", ["no_sponsorship"]),
        ("We do not provide sponsorship for visa status (e.g., H-1B).", ["no_sponsorship"]),
        ("Must be authorized to work in the US without employer sponsorship.", ["no_sponsorship"]),
        ("Must be authorized to work in the US.", ["authorized"]),
        ("Candidates must be legally authorized to be employed in the U.S.", ["authorized"]),
        ("A valid authorization to work in the United States is required", ["authorized"]),
    ],
)
def test_a_requirement_is_found(text: str, expected: list[str]) -> None:
    assert names(f"We build tools.\n{text}\nApply now.") == expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "We consider everyone without regard to race, citizenship or age.",
        "Equal opportunity regardless of US citizenship status.",
        "Visa sponsorship: we do sponsor visas!",
        "We aren't able to sponsor visas for every role and every candidate.",
        "We do sponsor and take over sponsorship of employment visas for this role.",
        "Security clearance is a plus, but not required.",
        "US citizenship preferred",
        "An active security clearance is beneficial but not necessary.",
        "No security clearance is required.",
        "Hold a US security clearance (preferred but not required)",
        "Work with executive sponsors, not without a plan for this role.",
        "A company-sponsored gym. No dress code for employees.",
        "An offer needs authorization without sponsorship for an export license.",
        "Help agencies improve services for US citizens across the whole country every day.",
        "Must be authorized to work in India.",
        "Payments with Visa and Mastercard are required.",
        "Handle customs clearance.",
        "Relocation help for candidates authorized to work for a US employer.",
    ],
)
def test_other_text_is_no_requirement(text: str) -> None:
    assert names(text) == []


def test_the_posting_is_quoted() -> None:
    [rule] = find_rules("Nice team. Must be a U.S. citizen. US citizenship is required.")
    assert (rule.label, rule.quote) == ("US citizens only", "Must be a US citizen.")
    long = find_rules("US citizenship is required " + "and more " * 100)[0].quote
    assert len(long) < LONGEST_QUOTE + 5 and long.endswith(" ...")


def test_only_us_jobs_have_rules_for_a_person_who_wants_the_us() -> None:
    assert job_rules([AUSTIN], NO_VISAS, ["us"])
    assert job_rules([AUSTIN, "Pune, India"], NO_VISAS, ["us"])
    assert not job_rules([AUSTIN], NO_VISAS, ["india"])
    assert not job_rules(["Pune, India"], NO_VISAS, ["india", "us"])
    assert not job_rules([AUSTIN, "Pune, India"], NO_VISAS, ["india", "us"])  # Pune is open


def test_what_is_closed_to_visas() -> None:
    assert closed_to_visas(find_rules(NO_VISAS))
    assert closed_to_visas(find_rules("Security clearance required."))
    assert not closed_to_visas(find_rules("Must be authorized to work in the US."))
    assert not closed_to_visas(())


# --- in the app ------------------------------------------------------------------------


def posting(title: str, text: str) -> NormalizedPosting:
    return NormalizedPosting(
        source="greenhouse",
        external_id=title,
        company="Example Corp",
        title=f"{title} Site Reliability Engineer",
        locations=(AUSTIN,),
        work_mode="hybrid",
        skills=("Kubernetes",),
        description_text=text,
        apply_url="https://boards.example.com/1",
        posted_at=NOW - timedelta(hours=5),
    )


@pytest.fixture
def db(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    """The example profile, looking for work in the US, and two jobs."""

    def wipe() -> None:
        with Session(engine) as s:
            for table in (Profile, Posting):
                s.execute(delete(table))
            s.commit()

    monkeypatch.setenv("JOBOPS_REGIONS", '["india", "us"]')
    get_settings.cache_clear()
    wipe()
    sync_profiles(engine, [EXAMPLE])
    places = [{"city": "United States", "work_modes": ["remote", "hybrid", "onsite"]}]
    with Session(engine) as s:
        s.execute(update(Profile).values(locations=places))
        s.commit()
    store_postings(
        engine,
        [
            posting("Open", "Run Kubernetes."),
            posting("Closed", f"Run Kubernetes.\n<b>{NO_VISAS}"),
        ],
    )
    score_stale(engine, now=NOW)
    yield engine
    wipe()
    get_settings.cache_clear()


def key(engine: Engine, title: str) -> int:
    with Session(engine) as s:
        return s.scalars(select(Posting.id).where(Posting.title.startswith(title))).one()


def totals(engine: Engine) -> tuple[float, float]:
    with Session(engine) as s:
        found = {
            title.split()[0]: total
            for title, total in s.execute(
                select(Posting.title, Prescore.total).join(
                    Prescore, Prescore.posting_id == Posting.id
                )
            )
        }
    return found["Open"], found["Closed"]


@pytest.fixture
def needs_visa(db: Engine) -> Callable[[bool], None]:
    def set_to(value: bool) -> None:
        with Session(db) as s:
            s.execute(
                update(Profile).values(visa_sponsorship_needed=value, content_sha256=str(value))
            )
            s.commit()

    return set_to


@pytest.fixture
def client(db: Engine) -> TestClient:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    return TestClient(app, base_url="http://127.0.0.1")


def test_the_pages_show_the_rule(db: Engine, client: TestClient) -> None:
    html = client.get("/").text
    assert html.count(">No visa sponsorship</li>") == 1
    for path in (f"/?job={key(db, 'Closed')}", f"/jobs/{key(db, 'Closed')}",
                 f"/jobs/{key(db, 'Closed')}/drawer"):  # fmt: skip
        page = client.get(path).text
        assert "Check this before you apply" in page
        assert f"&lt;b&gt;{NO_VISAS}" in page and "<b>Visa" not in page
    assert "Check this before" not in client.get(f"/jobs/{key(db, 'Open')}").text


def test_the_label_stays_after_a_click(db: Engine, client: TestClient) -> None:
    done = client.post(
        f"/jobs/{key(db, 'Closed')}/save?view=row",
        headers={"HX-Request": "true", "Sec-Fetch-Site": "same-origin"},
    )
    assert done.status_code == 200
    assert "No visa sponsorship" in done.text


def test_the_setting_lowers_the_pre_score(db: Engine, needs_visa: Callable[[bool], None]) -> None:
    before = totals(db)
    assert before[0] == before[1]  # the label alone moves no score
    needs_visa(True)
    score_stale(db, now=NOW)
    open_job, closed = totals(db)
    assert open_job == before[0]
    with Session(db) as s:
        row = s.scalars(select(Prescore).where(Prescore.posting_id == key(db, "Closed"))).one()
        assert (row.location, row.role_fit) == (0, 15)
        assert NO_VISA in row.details["location"]["why"]
    assert closed == pytest.approx(before[1] - 30)
    needs_visa(False)
    score_stale(db, now=NOW)
    assert totals(db) == before


def test_a_changed_text_is_scored_again(db: Engine, needs_visa: Callable[[bool], None]) -> None:
    needs_visa(True)
    score_stale(db, now=NOW)
    store_postings(db, [posting("Open", NO_VISAS)])
    score_stale(db, now=NOW)
    open_job, closed = totals(db)
    assert open_job == closed


@pytest.mark.parametrize("needed", [True, False])
def test_the_setting_lowers_the_agent_score(
    db: Engine, needs_visa: Callable[[bool], None], needed: bool
) -> None:
    needs_visa(needed)
    good = {"rating": 100, "note": "fits"}
    result = {
        **dict.fromkeys(("role_fit", "skills", "experience", "location"), good),
        "why": "Fits.",
        "matched_skills": ["Kubernetes"],
        "missing_skills": [],
    }
    make_backend([ScoreJob(db, "example", clock=lambda: NOW)]).accept(
        "score", str(key(db, "Closed")), result, Author("test-agent", "test-model")
    )
    with Session(db) as s:
        row = s.scalars(select(AgentScore)).one()
        assert (row.role_fit, row.location) == ((15, 0) if needed else (30, 15))


def test_the_tailoring_tasks_name_the_rule(db: Engine) -> None:
    job = TailorJob(db, "example")
    assert job.context(str(key(db, "Open")))["possible_knockouts"] == []
    [knockout] = job.context(str(key(db, "Closed")))["possible_knockouts"]
    assert knockout.startswith("No visa sponsorship: ") and NO_VISAS in knockout

    with Session(db) as s:
        profile_id = s.scalars(select(Profile.id)).one()
        s.add(
            BaseResume(
                profile_id=profile_id,
                role="devops",
                text="DevOps Engineer",
                source_file="made-up.docx",
                content_sha256="0" * 64,
                synced_at=NOW,
            )
        )
        s.commit()
    role = RoleTailorJob(db, "example")
    line = "Possible knockout: No visa sponsorship"
    assert line in role.context(f"{key(db, 'Closed')}:devops")["message"]
    assert "Possible knockout" not in role.context(f"{key(db, 'Open')}:devops")["message"]
