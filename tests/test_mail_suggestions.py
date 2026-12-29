"""Company emails in the tracker (JOB-120): nothing changes without a click."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, func, select, update
from sqlalchemy.orm import Session

from jobops.db.models import (
    Application,
    ApplicationEvent,
    JobEmail,
    JobEmailCandidate,
    Posting,
    Profile,
    User,
)
from jobops.mail_meaning import Kind
from jobops.mail_suggestions import accept, choose, ignore, overview
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.tracker import Stage, change_stage, tracked_jobs
from jobops.web.jobs import jobs_router

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 24, 15, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
APPLIED = NOW - 48 * HOUR
OWN = {"Sec-Fetch-Site": "same-origin"}
HTMX = {"HX-Request": "true"}


@pytest.fixture
def db(engine: Engine) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            for table in (JobEmail, Application, Posting, Profile):
                s.execute(delete(table))
            s.commit()

    wipe()
    sync_profiles(engine, [EXAMPLE])
    store_postings(
        engine,
        [
            NormalizedPosting(
                source="greenhouse",
                external_id=title,
                company="Example Corp",
                title=title,
                apply_url="https://boards.example.com/1",
            )
            for title in ("SRE", "QA")
        ],
    )
    for title in ("SRE", "QA"):
        go(engine, title, "applied", APPLIED)
    yield engine
    wipe()


@pytest.fixture
def client(db: Engine) -> TestClient:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    return TestClient(app, base_url="http://127.0.0.1", headers=OWN, follow_redirects=False)


def profile(engine: Engine) -> int:
    with Session(engine) as s:
        return s.scalars(select(Profile.id)).one()


def posting(engine: Engine, title: str) -> int:
    with Session(engine) as s:
        return s.scalars(select(Posting.id).where(Posting.title == title)).one()


def go(engine: Engine, title: str, stage: Stage, at: datetime) -> None:
    key, who = posting(engine, title), profile(engine)
    with Session(engine) as s:
        assert change_stage(s, who, key, stage, at)
        s.commit()


def mail(
    engine: Engine, kind: Kind, *titles: str, subject: str = "Hello", at: datetime = NOW - HOUR
) -> int:
    with Session(engine) as s:
        uid = (s.scalar(select(func.max(JobEmail.uid))) or 0) + 1
        email = JobEmail(
            user_id=s.scalars(select(User.id)).one(),
            mailbox="INBOX",
            uid_validity=1,
            uid=uid,
            message_id=f"<{uid}@example.com>",
            sender="Example Corp <hr@example.com>",
            subject=subject,
            received_at=at,
            matched_at=at,
            kind=kind,
        )
        s.add(email)
        s.flush()
        for title in titles:
            app = s.scalars(
                select(Application.id)
                .join(Posting, Posting.id == Application.posting_id)
                .where(Posting.title == title)
            ).one()
            s.add(JobEmailCandidate(job_email_id=email.id, application_id=app))
        s.commit()
        return email.id


def stage(engine: Engine, title: str) -> str:
    jobs = tracked_jobs(engine, profile(engine))
    return next(j.stage for j in jobs if j.title == title)


def waiting(engine: Engine) -> list[tuple[str, int, Stage | None]]:
    """(kind, how many jobs, suggested stage) of what waits for an answer."""
    found = overview(engine, profile(engine), NOW).suggestions
    return [(s.mail.kind, len(s.jobs), s.to) for s in found]


def test_accepting_moves_the_job_and_says_it_was_an_email(db: Engine, client: TestClient) -> None:
    id_ = mail(db, "interview", "SRE", subject="Pick a time")
    page = client.get("/tracker").text
    assert "Pick a time" in page
    assert "Move it to Interviewing?" in page
    assert stage(db, "SRE") == "applied"  # looking changes nothing

    url = f"/tracker/email/{id_}/accept/{posting(db, 'SRE')}/interviewing"
    assert f'hx-post="{url}?profile=example"' in page
    answer = client.post(url, headers=HTMX).text
    assert "Moved to interviewing." in answer
    assert "From your emails" not in answer
    assert "Interviewing, from an email" in answer
    assert "Interview: Pick a time" in answer  # still listed with its job
    assert (stage(db, "SRE"), stage(db, "QA")) == ("interviewing", "applied")
    job = next(j for j in tracked_jobs(db, profile(db)) if j.title == "SRE")
    assert [(c.after, c.from_email) for c in job.changes] == [
        ("applied", False),
        ("interviewing", True),
    ]
    assert "Nothing changed" in client.post(url, headers=HTMX).text  # an old tab
    assert len(job.changes) == 2


def test_an_ignored_email_does_not_come_back(db: Engine, client: TestClient) -> None:
    id_ = mail(db, "rejection", "SRE")
    answer = client.post(f"/tracker/email/{id_}/ignore", headers=HTMX).text
    assert "Email ignored." in answer
    assert waiting(db) == []
    assert "From your emails" not in client.get("/tracker").text
    assert stage(db, "SRE") == "applied"
    assert not accept(db, profile(db), id_, posting(db, "SRE"), "rejected", NOW)


def test_with_several_jobs_the_person_chooses_first(db: Engine, client: TestClient) -> None:
    id_ = mail(db, "rejection", "SRE", "QA")
    assert waiting(db) == [("rejection", 2, None)]
    page = client.get("/tracker").text
    assert "Which job is it about?" in page
    assert ">Accept<" not in page
    assert not accept(db, profile(db), id_, posting(db, "QA"), "rejected", NOW)

    client.post(f"/tracker/email/{id_}/job/{posting(db, 'QA')}", headers=HTMX)
    assert waiting(db) == [("rejection", 1, "rejected")]
    assert (stage(db, "SRE"), stage(db, "QA")) == ("applied", "applied")  # not moved yet
    assert not choose(db, profile(db), id_, posting(db, "SRE"))
    assert accept(db, profile(db), id_, posting(db, "QA"), "rejected", NOW)
    assert (stage(db, "SRE"), stage(db, "QA")) == ("applied", "rejected")


def test_what_changes_nothing_is_only_listed(db: Engine, client: TestClient) -> None:
    mail(db, "received", "SRE", subject="Thanks for applying")
    mail(db, "received", "SRE", "QA", subject="Thanks to both")
    assert waiting(db) == []
    page = client.get("/tracker").text
    assert page.count("Application received: Thanks for applying") == 1
    assert "Application received: Thanks to both" not in page  # with neither, not with both
    assert "Emails not linked to one job (1)" in page
    assert page.count("Thanks to both<") == 1


def test_an_email_not_about_an_application_is_not_shown(db: Engine, client: TestClient) -> None:
    mail(db, "unclear", subject="Seen")
    with Session(db) as s:
        s.execute(update(JobEmail).values(kind="other", subject="Not a job"))
        s.commit()
    assert overview(db, profile(db), NOW).unmatched == ()
    assert "Not a job" not in client.get("/tracker").text


def test_an_unclear_email_can_only_be_read_and_ignored(db: Engine, client: TestClient) -> None:
    id_ = mail(db, "unclear", "SRE")
    assert waiting(db) == [("unclear", 1, None)]
    page = client.get("/tracker").text
    assert ">Accept<" not in page
    assert ignore(db, profile(db), id_, NOW)
    assert waiting(db) == []


def test_old_news_is_not_suggested(db: Engine) -> None:
    mail(db, "interview", "SRE", at=NOW - 5 * HOUR)
    go(db, "SRE", "rejected", NOW - 2 * HOUR)
    assert waiting(db) == []
    mail(db, "interview", "SRE", at=NOW - HOUR)  # they came back
    assert waiting(db) == [("interview", 1, "interviewing")]


def test_a_job_moved_in_the_meantime_is_left_alone(db: Engine) -> None:
    id_ = mail(db, "interview", "SRE")
    go(db, "SRE", "offer", NOW)
    assert not accept(db, profile(db), id_, posting(db, "SRE"), "interviewing", NOW)
    assert stage(db, "SRE") == "offer"


def test_only_the_suggested_stage_and_job_are_accepted(db: Engine) -> None:
    id_ = mail(db, "rejection", "SRE")
    assert not accept(db, profile(db), id_, posting(db, "SRE"), "offer", NOW)
    assert not accept(db, profile(db), id_, posting(db, "QA"), "rejected", NOW)
    assert not accept(db, profile(db) + 1, id_, posting(db, "SRE"), "rejected", NOW)
    assert not ignore(db, profile(db) + 1, id_, NOW)
    assert not choose(db, profile(db) + 1, id_, posting(db, "SRE"))
    assert waiting(db) == [("rejection", 1, "rejected")]


def test_emails_that_fit_no_job_have_a_short_list(db: Engine, client: TestClient) -> None:
    ids = [mail(db, "unclear", subject=f"Notice {n}") for n in range(12)]
    mail(db, "unclear", subject="Long ago", at=NOW - timedelta(days=31))
    page = client.get("/tracker").text
    assert "Emails not linked to one job (10)" in page
    assert "Long ago" not in page
    assert "From your emails" not in page
    answer = client.post(f"/tracker/email/{ids[-1]}/ignore", headers=HTMX).text
    assert "Notice 11<" not in answer
    assert '<details class="unmatched" open>' in answer  # stays open for the next one


def test_email_text_is_plain_text(db: Engine, client: TestClient) -> None:
    bad = '<img src=x onerror=alert(1)> <a href="https://bad.example">https://bad.example</a>'
    mail(db, "offer", "SRE", subject=bad)
    mail(db, "unclear", subject=bad)
    mail(db, "received", "QA", subject=bad)
    page = client.get("/tracker").text
    assert "<img" not in page
    assert not re.search(r'(?:href|action|src)="[^"]*bad\.example', page)


def test_without_javascript_the_tracker_loads_again(db: Engine, client: TestClient) -> None:
    id_ = mail(db, "offer", "SRE")
    answer = client.post(f"/tracker/email/{id_}/accept/{posting(db, 'SRE')}/offer")
    assert (answer.status_code, answer.headers["location"]) == (303, "/tracker?profile=example")
    assert stage(db, "SRE") == "offer"


def test_refused_requests(db: Engine, client: TestClient) -> None:
    id_ = mail(db, "offer", "SRE")
    key = posting(db, "SRE")
    paths = [f"{id_}/accept/{key}/offer", f"{id_}/job/{key}", f"{id_}/ignore"]
    for path in paths:
        url = f"/tracker/email/{path}"
        assert client.post(url, headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
        assert client.post(f"{url}?profile=nobody").status_code == 404
        assert client.get(url).status_code == 405
    for path in ("x/ignore", f"{id_}/accept/{key}/hired", f"{id_}/job/x", "9" * 30 + "/ignore"):
        assert client.post(f"/tracker/email/{path}").status_code == 404
    assert waiting(db) == [("offer", 1, "offer")]


def test_the_history_outlives_the_email(db: Engine) -> None:
    id_ = mail(db, "offer", "SRE")
    assert accept(db, profile(db), id_, posting(db, "SRE"), "offer", NOW)
    with Session(db) as s:
        s.execute(delete(JobEmail))
        s.commit()
        assert s.scalar(select(func.count()).select_from(ApplicationEvent)) == 3
    assert stage(db, "SRE") == "offer"
