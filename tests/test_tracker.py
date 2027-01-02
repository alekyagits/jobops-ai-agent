"""The application tracker (JOB-49): allowed moves, and a dated event for every change."""

from __future__ import annotations

import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import get_args
from zoneinfo import ZoneInfo

import pytest
from alembic import command
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, delete, func, select, text, update
from sqlalchemy.orm import Session

from jobops.db import alembic_config
from jobops.db.models import (
    APPLICATION_STATES,
    Application,
    ApplicationEvent,
    EvalLabel,
    Posting,
    Profile,
)
from jobops.decisions import decide
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.retention import purge
from jobops.tracker import (
    FIRST,
    MOVES,
    Change,
    Stage,
    furthest,
    move,
    needs_follow_up,
    sent_since,
    set_weekly_goal,
    tracked_jobs,
    week_start,
    weekly_goal,
)
from jobops.web.jobs import jobs_router

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
DAY = timedelta(days=1)
HTMX = {"HX-Request": "true"}
OWN = {"Sec-Fetch-Site": "same-origin"}


@pytest.fixture
def db(engine: Engine) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            for table in (Application, EvalLabel, Posting, Profile):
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
            )
        ],
    )
    yield engine
    wipe()


def ids(engine: Engine) -> tuple[int, int]:
    with Session(engine) as s:
        return s.scalars(select(Profile.id)).one(), s.scalars(select(Posting.id)).one()


def current(engine: Engine) -> tuple[str, datetime]:
    with Session(engine) as s:
        app = s.scalars(select(Application)).one()
        return app.state, app.changed_at


def put(engine: Engine, stage: Stage) -> None:
    """Start at a stage, without a history."""
    profile, posting = ids(engine)
    with Session(engine) as s:
        s.add(Application(profile_id=profile, posting_id=posting, state=stage))
        s.commit()


def history(engine: Engine, profile_id: int, posting_id: int) -> list[Change]:
    jobs = tracked_jobs(engine, profile_id)
    return [c for job in jobs if job.posting_id == posting_id for c in job.changes]


def events(engine: Engine) -> int:
    with Session(engine) as s:
        return s.scalar(select(func.count()).select_from(ApplicationEvent)) or 0


def test_every_stage_is_covered() -> None:
    assert set(MOVES) == set(APPLICATION_STATES) == set(get_args(Stage.__value__))


def test_every_change_is_recorded(db: Engine) -> None:
    path: list[Stage] = ["saved", "applied", "interviewing", "offer"]
    for day, stage in enumerate(path):
        assert move(db, *ids(db), stage, NOW + day * DAY)
    assert current(db) == ("offer", NOW + 3 * DAY)
    assert history(db, *ids(db)) == [
        Change(None, "saved", NOW),
        Change("saved", "applied", NOW + DAY),
        Change("applied", "interviewing", NOW + 2 * DAY),
        Change("interviewing", "offer", NOW + 3 * DAY),
    ]


@pytest.mark.parametrize("before", APPLICATION_STATES)
@pytest.mark.parametrize("after", APPLICATION_STATES)
def test_only_the_listed_moves_are_allowed(db: Engine, before: Stage, after: Stage) -> None:
    put(db, before)
    allowed = after in MOVES[before]
    assert move(db, *ids(db), after, NOW) is allowed
    assert current(db)[0] == (after if allowed else before)
    assert history(db, *ids(db)) == ([Change(before, after, NOW)] if allowed else [])


@pytest.mark.parametrize("stage", APPLICATION_STATES)
def test_entering_the_tracker(db: Engine, stage: Stage) -> None:
    assert move(db, *ids(db), stage, NOW) is (stage in FIRST)
    assert events(db) == (1 if stage in FIRST else 0)


def test_the_buttons_write_history_too(db: Engine) -> None:
    decide(db, *ids(db), "save", NOW)
    decide(db, *ids(db), "save", NOW + DAY)  # no change, so no event
    decide(db, *ids(db), "applied", NOW + 2 * DAY)
    decide(db, *ids(db), "save", NOW + 3 * DAY)
    assert [(c.before, c.after) for c in history(db, *ids(db))] == [
        (None, "saved"),
        ("saved", "applied"),
        ("applied", "saved"),
    ]


def test_dropping_a_saved_job_removes_its_history(db: Engine) -> None:
    decide(db, *ids(db), "save", NOW)
    decide(db, *ids(db), "undo", NOW)
    assert history(db, *ids(db)) == []
    assert events(db) == 0


def test_two_changes_at_once_leave_one_event(db: Engine) -> None:
    where = ids(db)
    stages: tuple[Stage, ...] = ("applied", "interviewing")
    for stage in stages:
        with ThreadPoolExecutor(4) as pool:
            clicks = [pool.submit(move, db, *where, stage, NOW) for _ in range(4)]
        assert [click.result() for click in clicks].count(True) == 1
    assert events(db) == 2


@pytest.mark.parametrize("stage", APPLICATION_STATES)
def test_tracked_postings_are_kept_at_every_stage(db: Engine, stage: Stage) -> None:
    put(db, stage)
    with Session(db) as s:
        s.execute(update(Posting).values(status="closed", closed_at=NOW - 60 * DAY))
        s.commit()
    report = purge(db, days=14, now=NOW)
    assert (report.postings, report.kept_tracked) == (0, 1)


def test_the_migration_starts_a_history_for_tracked_jobs(db: Engine, db_url: str) -> None:
    put(db, "applied")
    changed = current(db)[1]
    config = alembic_config(db_url)
    command.downgrade(config, "0010")
    command.upgrade(config, "head")
    other = create_engine(db_url)
    with other.connect() as conn:
        rows = conn.execute(text("SELECT from_state, to_state, at FROM application_event")).all()
    other.dispose()
    assert [tuple(r) for r in rows] == [(None, "applied", changed)]


@pytest.mark.parametrize(
    ("path", "reached"),
    [
        (["saved"], (0, 0, 0)),
        (["applied"], (1, 0, 0)),
        (["applied", "rejected"], (1, 0, 0)),
        (["applied", "interviewing", "rejected"], (1, 1, 0)),
        (["applied", "offer", "withdrawn"], (1, 1, 1)),
        (["applied", "interviewing", "applied"], (1, 0, 0)),  # the interview was a slip
        (["applied", "saved"], (0, 0, 0)),
    ],
)
def test_how_far_a_job_got(db: Engine, path: list[Stage], reached: tuple[int, int, int]) -> None:
    for stage in path:
        assert move(db, *ids(db), stage, NOW)
    jobs = tracked_jobs(db, ids(db)[0])
    assert tuple(furthest(jobs, s) for s in ("applied", "interviewing", "offer")) == reached


# --- the page ---------------------------------------------------------------------------


BOARD = "/tracker?view=board"


@pytest.fixture
def client(db: Engine) -> TestClient:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    return TestClient(app, base_url="http://127.0.0.1", headers=OWN, follow_redirects=False)


def counts(html: str) -> dict[str, int]:
    """The number at the top of each column."""
    found = re.findall(r"<h2 [^>]*><strong>(\d+)</strong> (\w+)", html)
    return {stage: int(number) for number, stage in found}


def buttons(html: str) -> list[str]:
    """The buttons on the cards, not those of the weekly goal."""
    return re.findall(r"<button data-to[^>]*>([^<]+)</button>", html)


def column(html: str, stage: str) -> str:
    return html.split(f'<section class="column tile-{stage}"')[1].split("</section>")[0]


def test_an_empty_tracker(client: TestClient) -> None:
    html = client.get(BOARD).text
    assert "No jobs here yet" in html
    assert set(counts(html).values()) == {0}
    assert len(counts(html)) == 6


def test_jobs_are_listed_by_stage_with_history(db: Engine, client: TestClient) -> None:
    move(db, *ids(db), "saved", NOW)
    move(db, *ids(db), "applied", datetime(2026, 12, 17, 20, 0, tzinfo=UTC))  # 01:30 in India
    html = client.get(BOARD).text
    assert counts(html)["Applied"] == 1
    assert "Site Reliability Engineer" in column(html, "applied")
    assert "Site Reliability Engineer" not in column(html, "saved")
    assert "Applied on 18 Dec 2026" in html
    assert re.findall(r"</time> (\w+)", html) == ["Saved", "Applied"]
    assert "applied to 1 job:" in html
    assert buttons(html) == ["Interviewing", "Offer", "Rejected", "Withdrawn", "Back to saved"]


def test_a_button_moves_the_job_and_the_counts(db: Engine, client: TestClient) -> None:
    posting = ids(db)[1]
    move(db, *ids(db), "applied", NOW)
    resp = client.post(f"/tracker/{posting}/interviewing?view=board", headers=HTMX)
    assert resp.status_code == 200
    assert "<html" not in resp.text
    assert "Moved to interviewing: Site Reliability Engineer, Example Corp." in resp.text
    assert (counts(resp.text)["Applied"], counts(resp.text)["Interviewing"]) == (0, 1)
    assert current(db) == ("interviewing", NOW)


def test_a_move_that_no_longer_fits_changes_nothing(db: Engine, client: TestClient) -> None:
    move(db, *ids(db), "saved", NOW)
    resp = client.post(f"/tracker/{ids(db)[1]}/offer", headers=HTMX)
    assert "Nothing was moved" in resp.text
    assert current(db)[0] == "saved"


def test_without_javascript_the_tracker_loads_again(db: Engine, client: TestClient) -> None:
    move(db, *ids(db), "saved", NOW)
    resp = client.post(f"/tracker/{ids(db)[1]}/applied?profile=example")
    assert (resp.status_code, resp.headers["location"]) == (303, "/tracker?profile=example")
    assert current(db)[0] == "applied"


def test_refused_requests(db: Engine, client: TestClient) -> None:
    posting = ids(db)[1]
    assert client.post(f"/tracker/{posting}/saved").status_code == 404  # not tracked
    assert events(db) == 0
    move(db, *ids(db), "saved", NOW)
    for path in (f"{posting}/hired", "abc/applied", "999/applied", f"{posting}/applied?profile=x"):
        assert client.post(f"/tracker/{path}").status_code == 404
    other = {"Sec-Fetch-Site": "cross-site"}
    assert client.post(f"/tracker/{posting}/applied", headers=other).status_code == 403
    assert client.get("/tracker", headers={"Host": "evil.example.com"}).status_code == 421
    assert client.get("/tracker?profile=nobody").status_code == 404
    assert current(db)[0] == "saved"


def test_titles_are_escaped(db: Engine, client: TestClient) -> None:
    move(db, *ids(db), "applied", NOW)
    with Session(db) as s:
        s.execute(update(Posting).values(title="<script>x</script>", status="closed"))
        s.commit()
    html = client.get(BOARD).text
    assert "<script>x" not in html
    assert "no longer lists this job" in html


def test_every_allowed_move_is_on_the_card(db: Engine, client: TestClient) -> None:
    """board.js drops a card by pressing the button of that stage."""
    for stage in get_args(Stage.__value__):
        with Session(db) as s:
            s.execute(delete(Application))
            s.commit()
        put(db, stage)
        card = column(client.get(BOARD).text, stage)
        assert re.findall(r'data-to="(\w+)"', card) == list(MOVES[stage])
        assert 'draggable="true"' in card


# --- the weekly goal (JOB-137) ----------------------------------------------------------

INDIA = ZoneInfo("Asia/Kolkata")
MONDAY = datetime(2026, 12, 14, tzinfo=INDIA)


def test_a_week_starts_on_monday_in_the_time_zone_of_the_app() -> None:
    assert week_start(NOW, INDIA) == MONDAY
    assert week_start(MONDAY, INDIA) == MONDAY
    assert week_start(MONDAY - timedelta(seconds=1), INDIA) == MONDAY - 7 * DAY
    # 20:00 on Sunday in London is Monday in India
    assert week_start(datetime(2026, 12, 13, 20, 0, tzinfo=UTC), INDIA) == MONDAY


@pytest.mark.parametrize(
    ("path", "sent"),
    [
        (["saved"], 0),
        (["applied"], 1),
        (["applied", "rejected"], 1),
        (["applied", "saved"], 0),  # it was a slip
        (["applied", "saved", "applied"], 1),
    ],
)
def test_applications_sent_this_week(db: Engine, path: list[Stage], sent: int) -> None:
    for i, stage in enumerate(path):
        assert move(db, *ids(db), stage, MONDAY + i * DAY)
    jobs = tracked_jobs(db, ids(db)[0])
    assert sent_since(jobs, MONDAY) == sent
    assert sent_since(jobs, MONDAY + 7 * DAY) == 0


def test_a_reopened_application_is_not_a_new_one(db: Engine) -> None:
    move(db, *ids(db), "applied", MONDAY - DAY)
    move(db, *ids(db), "rejected", MONDAY)
    move(db, *ids(db), "applied", MONDAY + DAY)
    assert sent_since(tracked_jobs(db, ids(db)[0]), MONDAY) == 0


def test_the_weekly_goal_is_set_reached_and_removed(db: Engine, client: TestClient) -> None:
    profile = ids(db)[0]
    page = client.get(BOARD).text
    assert "Set a weekly goal" in page
    assert "<progress" not in page
    page = client.post("/tracker/goal", data={"goal": "2"}, headers=HTMX).text
    assert "Weekly goal set to 2." in page
    assert "This week: 0 of 2 applications" in page
    assert "2 to go" in page
    move(db, *ids(db), "applied", NOW)
    assert '<progress value="1" max="2"' in client.get(BOARD).text
    set_weekly_goal(db, profile, 1)
    assert "Goal reached" in client.get(BOARD).text
    answer = client.post("/tracker/goal", data={"goal": "1", "remove": "1"})  # no JavaScript
    assert (answer.status_code, answer.headers["location"]) == (303, "/tracker?profile=example")
    assert weekly_goal(db, profile) is None


@pytest.mark.parametrize("goal", ["", "0", "-1", "100", "1.5", "ten", "9" * 5000, "\u0663"])
def test_a_wrong_goal_changes_nothing(db: Engine, client: TestClient, goal: str) -> None:
    set_weekly_goal(db, ids(db)[0], 4)
    assert client.post("/tracker/goal", data={"goal": goal}).status_code == 422
    other = {"Sec-Fetch-Site": "cross-site"}
    assert client.post("/tracker/goal", data={"goal": "5"}, headers=other).status_code == 403
    assert weekly_goal(db, ids(db)[0]) == 4


def test_a_profile_sync_keeps_the_goal(db: Engine) -> None:
    set_weekly_goal(db, ids(db)[0], 4)
    with Session(db) as s:
        s.execute(update(Profile).values(content_sha256="old"))  # so that the sync writes it
        s.commit()
    sync_profiles(db, [EXAMPLE])
    assert weekly_goal(db, ids(db)[0]) == 4


# --- the list and the follow-ups (JOB-139) ----------------------------------------------


def tabs(html: str) -> dict[str, int]:
    return {tab: int(n) for tab, n in re.findall(r">(\w+) <b>(\d+)</b></a>", html)}


def group(html: str, name: str) -> str:
    found = html.split(f'<section class="group {name}"')
    return found[1].split("</section>")[0] if len(found) > 1 else ""


def test_the_list_comes_first_and_has_a_tab_per_stage(db: Engine, client: TestClient) -> None:
    move(db, *ids(db), "applied", NOW - DAY)
    html = client.get("/tracker").text
    assert tabs(html) == {
        "All": 1, "Applied": 1, "Interviewing": 0, "Offer": 0, "Saved": 0, "Closed": 0,
    }  # fmt: skip
    assert "Site Reliability Engineer" in group(html, "rest")
    assert ">1 day</time>" in html
    assert buttons(html) == ["Interviewing", "Offer", "Rejected", "Withdrawn", "Back to saved"]
    assert "No jobs at this stage" in client.get("/tracker?tab=offer").text
    move(db, *ids(db), "rejected", NOW)
    assert "Site Reliability Engineer" in client.get("/tracker?tab=closed").text


@pytest.mark.parametrize("query", ["view=x&tab=x&order=x", "tab=%3Cb%3E", "view=&tab=&order="])
def test_an_unknown_look_is_the_usual_one(db: Engine, client: TestClient, query: str) -> None:
    move(db, *ids(db), "applied", NOW)
    assert client.get(f"/tracker?{query}").text == client.get("/tracker").text


def test_buttons_keep_the_tab_and_the_order(db: Engine, client: TestClient) -> None:
    move(db, *ids(db), "applied", NOW)
    look = "profile=example&tab=applied&order=oldest"
    assert f"/interviewing?{look.replace('&', '&amp;')}" in client.get(f"/tracker?{look}").text
    answer = client.post(f"/tracker/{ids(db)[1]}/interviewing?{look}")  # no JavaScript
    assert answer.headers["location"] == f"/tracker?{look}"


def test_the_orders(db: Engine, client: TestClient) -> None:
    more = [("2", "Zeta Labs", "QA Engineer"), ("3", "Alpha Works", "Cloud Engineer")]
    store_postings(
        db,
        [
            NormalizedPosting(
                source="greenhouse",
                external_id=key,
                company=company,
                title=title,
                locations=("Hyderabad, India",),
                apply_url=f"https://boards.example.com/{key}",
            )
            for key, company, title in more
        ],
    )
    with Session(db) as s:
        profile = s.scalars(select(Profile.id)).one()
        jobs = {p.company_name: p.id for p in s.scalars(select(Posting))}
    for i, company in enumerate(("Zeta Labs", "Alpha Works", "Example Corp")):
        move(db, profile, jobs[company], "applied", NOW - (5 - i) * DAY)

    def order(query: str) -> list[str]:
        html = client.get(f"/tracker?order={query}").text
        return re.findall(r'<p class="company">([^<]+?) *<', html)

    assert order("latest") == ["Example Corp", "Alpha Works", "Zeta Labs"]
    assert order("oldest") == ["Zeta Labs", "Alpha Works", "Example Corp"]
    assert order("company") == ["Alpha Works", "Example Corp", "Zeta Labs"]


@pytest.mark.parametrize(
    ("stage", "ago", "due"),
    [
        ("applied", 13, False),
        ("applied", 14, True),
        ("interviewing", 14, True),
        ("saved", 30, False),
        ("offer", 30, False),
        ("rejected", 30, False),
    ],
)
def test_when_to_follow_up(
    db: Engine, client: TestClient, stage: Stage, ago: int, due: bool
) -> None:
    put(db, stage)
    with Session(db) as s:
        s.execute(update(Application).values(changed_at=NOW - ago * DAY))
        s.commit()
    assert bool(group(client.get("/tracker").text, "due")) == due
    assert ("Follow up</span>" in client.get(BOARD).text) == due


def test_an_email_of_the_company_is_an_answer(db: Engine) -> None:
    move(db, *ids(db), "applied", NOW - 20 * DAY)
    [job] = tracked_jobs(db, ids(db)[0])
    assert needs_follow_up(job, NOW, INDIA)
    assert not needs_follow_up(job, NOW, INDIA, heard=NOW - 5 * DAY)
    assert needs_follow_up(job, NOW, INDIA, heard=NOW - 15 * DAY)


def test_followed_up_starts_the_wait_again(db: Engine, client: TestClient) -> None:
    url = f"/tracker/{ids(db)[1]}/followed-up"
    assert client.post(url, headers=HTMX).status_code == 404  # not tracked
    move(db, *ids(db), "applied", NOW - 20 * DAY)
    page = client.post(url, headers=HTMX).text
    assert "The reminder is back in 14 days." in page
    assert not group(page, "due")
    assert "Followed up on 15 Dec 2026" in page
    assert current(db) == ("applied", NOW - 20 * DAY)  # no change of the stage
    [job] = tracked_jobs(db, ids(db)[0])
    assert needs_follow_up(job, NOW + 14 * DAY, INDIA)
    move(db, *ids(db), "rejected", NOW + DAY)
    assert "Nothing changed" in client.post(url, headers=HTMX).text
    other = {"Sec-Fetch-Site": "cross-site"}
    assert client.post(url, headers=other).status_code == 403
