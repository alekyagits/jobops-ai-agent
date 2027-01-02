"""Save, skip and applied (JOB-47): the tracker, the labels and the buttons."""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.orm import Session

from jobops.db.models import Application, EvalLabel, Posting, Profile
from jobops.decisions import Action, decide
from jobops.evals import save_labels
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.retention import purge
from jobops.scoring.agent import ScoreJob
from jobops.scoring.prescore import score_stale
from jobops.web.jobs import jobs_router

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
HTMX = {"HX-Request": "true"}
OWN = {"Sec-Fetch-Site": "same-origin"}
SRE = "Site Reliability Engineer"
BACKEND = "Backend Engineer"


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
                external_id=title,
                company="Example Corp",
                title=title,
                locations=("Hyderabad, India",),
                apply_url="https://boards.example.com/1",
                posted_at=NOW - timedelta(days=1),
            )
            for title in (SRE, BACKEND)
        ],
    )
    score_stale(engine, now=NOW)
    yield engine
    wipe()


@pytest.fixture
def client(db: Engine) -> TestClient:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    return TestClient(app, base_url="http://127.0.0.1", headers=OWN, follow_redirects=False)


def ids(engine: Engine, title: str = SRE) -> tuple[int, int]:
    with Session(engine) as s:
        return (
            s.scalars(select(Profile.id)).one(),
            s.scalars(select(Posting.id).where(Posting.title == title)).one(),
        )


def state(engine: Engine) -> tuple[str | None, str | None]:
    """(tracker stage, label) of the SRE job."""
    _, posting = ids(engine)
    with Session(engine) as s:
        return (
            s.scalar(select(Application.state).where(Application.posting_id == posting)),
            s.scalar(select(EvalLabel.label).where(EvalLabel.posting_id == posting)),
        )


def set_stage(engine: Engine, stage: str) -> None:
    with Session(engine) as s:
        s.execute(update(Application).values(state=stage))
        s.commit()


def titles(html: str) -> list[str]:
    return re.findall(r"<h2><a [^>]*>([^<]+)", html)


def buttons(html: str) -> list[str]:
    return re.findall(r'<button formaction[^>]*aria-label="([^":]+)', html)


@pytest.mark.parametrize(
    ("actions", "expected"),
    [
        (["save"], ("saved", "good")),
        (["skip"], (None, "bad")),
        (["applied"], ("applied", "good")),
        (["save", "applied"], ("applied", "good")),
        (["save", "skip"], (None, "bad")),
        (["skip", "save"], ("saved", "good")),
        (["skip", "applied"], ("applied", "good")),
        (["save", "undo"], (None, None)),
        (["skip", "undo"], (None, None)),
        (["applied", "save"], ("saved", "good")),
        (["applied", "skip"], ("applied", "good")),  # a sent application is not dropped
        (["applied", "undo"], ("applied", "good")),
        (["undo"], (None, None)),
    ],
)
def test_decisions(
    db: Engine, actions: list[Action], expected: tuple[str | None, str | None]
) -> None:
    for action in actions:
        decide(db, *ids(db), action, NOW)
    assert state(db) == expected


def test_later_stages_are_left_alone(db: Engine) -> None:
    decide(db, *ids(db), "applied", NOW)
    set_stage(db, "interviewing")
    for action in ("save", "skip", "applied", "undo"):
        assert not decide(db, *ids(db), action, NOW)
    assert state(db) == ("interviewing", "good")


def test_repeating_a_decision_keeps_its_date(db: Engine) -> None:
    decide(db, *ids(db), "save", NOW)
    decide(db, *ids(db), "save", NOW + timedelta(days=1))
    with Session(db) as s:
        assert s.scalars(select(Application.changed_at)).one() == NOW
    decide(db, *ids(db), "applied", NOW + timedelta(days=2))
    with Session(db) as s:
        row = s.scalars(select(Application)).one()
        assert (row.created_at, row.changed_at) == (NOW, NOW + timedelta(days=2))


def test_labels_from_a_spreadsheet(db: Engine) -> None:
    profile, posting = ids(db)
    with Session(db) as s:
        fingerprint = s.get_one(Posting, posting).fingerprint
    save_labels(db, "example", {fingerprint: ("good", "nice team")})
    assert not decide(db, profile, posting, "undo", NOW)  # nothing was decided here
    assert state(db) == (None, "good")
    decide(db, profile, posting, "skip", NOW)
    with Session(db) as s:
        label = s.scalars(select(EvalLabel)).one()
        assert (label.label, label.note) == ("bad", "nice team")


def test_skipped_postings_are_not_offered_for_scoring(db: Engine) -> None:
    job = ScoreJob(db, "example", clock=lambda: NOW)
    _, sre = ids(db)
    assert str(sre) in job.pending(10)
    decide(db, *ids(db), "skip", NOW)
    assert str(sre) not in job.pending(10)
    decide(db, *ids(db), "save", NOW)
    assert str(sre) in job.pending(10)


def test_a_tracked_posting_is_never_deleted(db: Engine) -> None:
    decide(db, *ids(db), "save", NOW)
    with Session(db) as s:
        s.execute(update(Posting).values(status="closed", closed_at=NOW - timedelta(days=30)))
        s.execute(delete(EvalLabel))  # the tracker alone protects it
        s.commit()
    report = purge(db, days=14, now=NOW)
    assert (report.postings, report.kept_tracked) == (1, 1)
    assert state(db)[0] == "saved"


# --- the buttons ------------------------------------------------------------------------


def test_skip_in_the_list_leaves_an_undo_line(db: Engine, client: TestClient) -> None:
    _, posting = ids(db)
    assert (
        buttons(client.get("/").text)
        == [
            "Tailor resume",
            "Save",
            "Mark applied",
            "Skip this job",
        ]
        * 2
    )
    resp = client.post(f"/jobs/{posting}/skip?view=row", headers=HTMX)
    assert resp.status_code == 200
    assert resp.text.strip().startswith('<li class="skipped"')
    assert buttons(resp.text) == ["Undo"]
    html = client.get("/").text
    assert titles(html) == [BACKEND]
    assert "<b>2</b> open jobs " in html and "1 skipped, not shown" in html
    assert titles(client.get("/?show=skipped").text) == [SRE]
    back = client.post(f"/jobs/{posting}/undo?view=row", headers=HTMX)
    assert titles(back.text) == [SRE]
    assert buttons(back.text) == ["Tailor resume", "Save", "Mark applied", "Skip this job"]


def test_an_applied_job_leaves_the_list(db: Engine, client: TestClient) -> None:
    _, posting = ids(db)
    row = client.post(f"/jobs/{posting}/applied?view=row", headers=HTMX).text
    assert row.strip().startswith('<li class="skipped"')  # one line, until the list loads again
    assert "Applied" in row and f"/jobs/{posting}/save?" in row
    html = client.get("/").text
    assert titles(html) == [BACKEND]
    assert "<b>2</b> open jobs " in html and "1 applied, not shown" in html
    for address in ("/?sort=newest", "/?mode=unknown", "/?days=30", "/?page=2", "/?score=50"):
        assert SRE not in titles(client.get(address).text)
    assert titles(client.get("/?show=applied").text) == [SRE]
    client.post(f"/jobs/{posting}/save?view=card", headers=HTMX)  # not applied yet
    html = client.get("/").text
    assert sorted(titles(html)) == sorted([BACKEND, SRE]) and "not shown" not in html


@pytest.mark.parametrize("stage", ["interviewing", "offer", "rejected", "withdrawn"])
def test_a_job_at_a_later_stage_stays_out_of_the_list(
    db: Engine, client: TestClient, stage: str
) -> None:
    decide(db, *ids(db), "applied", NOW)
    set_stage(db, stage)
    assert titles(client.get("/").text) == [BACKEND]
    assert titles(client.get("/?show=applied").text) == [SRE]


def test_the_list_says_why_it_is_empty(db: Engine, client: TestClient) -> None:
    profile, posting = ids(db)
    with Session(db) as s:
        other = s.scalars(select(Posting.id).where(Posting.title == BACKEND)).one()
    decide(db, profile, posting, "applied", NOW)
    decide(db, profile, other, "applied", NOW)
    assert "You already applied to all 2 of these jobs" in client.get("/").text
    set_stage(db, "applied")
    with Session(db) as s:
        s.execute(delete(Application).where(Application.posting_id == other))
        s.commit()
    decide(db, profile, other, "skip", NOW)
    html = client.get("/").text
    assert "1 applied and 1 skipped, not shown" in html
    assert "You already applied to or skipped all 2 of these jobs" in html


def toast(html: str) -> tuple[str, str | None]:
    """The message after a click, and the action its Undo asks for."""
    part = html[html.index('hx-swap-oob="innerHTML:#toast"') :]
    text = re.search(r"</svg><span>([^<]+)</span>", part)
    back = re.search(r'hx-post="/jobs/\d+/(\w+)\?[^"]*back=1"', part)
    assert text is not None
    return text[1], back[1] if back else None


@pytest.mark.parametrize(
    ("before", "action"),
    [
        ([], "save"),
        ([], "applied"),
        ([], "skip"),
        (["save"], "applied"),
        (["save"], "skip"),
        (["save"], "undo"),
        (["applied"], "save"),
        (["skip"], "undo"),
    ],
)
def test_undo_in_the_message_takes_every_click_back(
    db: Engine, client: TestClient, before: list[Action], action: str
) -> None:
    _, posting = ids(db)
    for step in before:
        decide(db, *ids(db), step, NOW)
    was = state(db)
    text, back = toast(client.post(f"/jobs/{posting}/{action}?view=row", headers=HTMX).text)
    assert text and back
    assert state(db) != was
    after = client.post(f"/jobs/{posting}/{back}?view=row&back=1", headers=HTMX).text
    assert toast(after) == ("Undone", None)
    assert state(db) == was


def test_a_click_that_changes_nothing_has_no_message(db: Engine, client: TestClient) -> None:
    _, posting = ids(db)
    set_up = client.post(f"/jobs/{posting}/applied?view=row", headers=HTMX)
    assert "#toast" in set_up.text
    assert "#toast" not in client.post(f"/jobs/{posting}/skip?view=row", headers=HTMX).text
    assert "#toast" not in client.post(f"/jobs/{posting}/save?view=card", headers=HTMX).text


def test_applied_can_be_retracted_only_at_once(db: Engine) -> None:
    decide(db, *ids(db), "applied", NOW)
    assert not decide(db, *ids(db), "retract", NOW + timedelta(minutes=11))
    assert decide(db, *ids(db), "retract", NOW + timedelta(minutes=9))
    assert state(db) == (None, None)
    assert not decide(db, *ids(db), "retract", NOW)
    decide(db, *ids(db), "save", NOW)
    assert not decide(db, *ids(db), "retract", NOW)
    decide(db, *ids(db), "applied", NOW)
    assert not decide(db, *ids(db), "retract", NOW)  # it was saved before: that has a history
    assert state(db) == ("applied", "good")


def test_the_heart_and_the_tick_stay_pressed(db: Engine, client: TestClient) -> None:
    _, posting = ids(db)

    def pressed(html: str) -> list[tuple[str, str]]:
        return re.findall(r'aria-label="([^":]+):[^"]*" title="[^"]*" aria-pressed="(\w+)"', html)

    assert pressed(client.get("/").text)[:2] == [("Save", "false"), ("Mark applied", "false")]
    html = client.post(f"/jobs/{posting}/save?view=row", headers=HTMX).text
    assert pressed(html) == [("Save", "true"), ("Mark applied", "false")]
    html = client.post(f"/jobs/{posting}/applied?view=row", headers=HTMX).text
    assert pressed(html) == [("Mark applied", "true")]
    assert f"/jobs/{posting}/save?" in html  # a second click: not applied yet


def test_the_card_shows_the_decision(db: Engine, client: TestClient) -> None:
    _, posting = ids(db)
    resp = client.post(f"/jobs/{posting}/save?view=card", headers=HTMX)
    assert '<div id="decision"' in resp.text
    assert "<html" not in resp.text
    assert "Saved today" in resp.text
    assert buttons(resp.text) == ["Mark applied", "Skip this job", "Undo", "Tailor resume"]
    client.post(f"/jobs/{posting}/applied?view=card", headers=HTMX)
    html = client.get(f"/jobs/{posting}").text
    assert "Applied today" in html
    assert buttons(html) == ["Not applied yet", "Tailor resume"]
    set_stage(db, "offer")
    assert buttons(client.get(f"/jobs/{posting}").text) == ["Tailor resume"]


def test_old_jobs_stay_and_closed_ones_only_if_applied_to(db: Engine, client: TestClient) -> None:
    assert "No saved jobs yet" in client.get("/?show=saved").text
    decide(db, *ids(db), "save", NOW)

    def change(**values: object) -> None:
        with Session(db) as s:
            s.execute(update(Posting).where(Posting.title == SRE).values(**values))
            s.commit()

    change(posted_at=NOW - timedelta(days=200))
    html = client.get("/?show=saved").text
    assert titles(html) == [SRE]
    assert "<b>1</b> saved job " in html
    change(status="closed")
    assert titles(client.get("/?show=saved").text) == []
    assert titles(client.get("/").text) == [BACKEND]
    assert titles(client.get("/?show=applied").text) == []
    set_stage(db, "interviewing")
    html = client.get("/?show=applied").text
    assert titles(html) == [SRE]
    assert "<li>Closed</li>" in html


def tile_counts(html: str) -> dict[str, int]:
    found = re.findall(r"<span>([^<]+)</span> <b>(\d+)</b>", html)
    return {label: int(count) for label, count in found}


def test_the_tiles_count_what_their_filter_shows(db: Engine, client: TestClient) -> None:
    profile, posting = ids(db)
    other = next(
        int(n) for n in re.findall(r"/jobs/(\d+)\?", client.get("/").text) if int(n) != posting
    )
    decide(db, profile, posting, "applied", NOW)
    set_stage(db, "interviewing")
    decide(db, profile, other, "save", NOW)
    html = client.get("/?sort=newest&city=Hyderabad").text
    counts = tile_counts(html)
    assert (counts["Saved"], counts["Applied"], counts["Interviews"]) == (1, 1, 1)
    stats = html[html.index('id="stats"') : html.index("</nav>", html.index('id="stats"'))]
    urls = re.findall(r'<a class="tile-\w+" href="([^"]+)"', stats)
    for url, count in zip(urls, counts.values(), strict=True):
        assert "sort=newest" in url
        assert "city=" not in url  # a tile replaces the other filters
        page = client.get(url.replace("&amp;", "&")).text
        away = re.search(r"(\d+) applied, not shown", page)  # it counts, and the list says so
        assert len(titles(page)) + (int(away[1]) if away else 0) == count
        assert page.count('aria-current="true"') == 1


def test_a_click_in_the_list_also_updates_the_tiles(db: Engine, client: TestClient) -> None:
    _, posting = ids(db)
    row = client.post(f"/jobs/{posting}/save?view=row", headers=HTMX).text
    assert 'id="stats" aria-label="Quick filters" hx-swap-oob="true"' in row
    assert tile_counts(row)["Saved"] == 1
    assert f'id="why-{posting}"' in row
    assert 'id="stats"' not in client.post(f"/jobs/{posting}/undo?view=card", headers=HTMX).text


def test_no_interviews_points_to_the_tracker(client: TestClient) -> None:
    assert "No interviews yet" in client.get("/?show=interviewing").text


def test_without_javascript_the_page_loads_again(db: Engine, client: TestClient) -> None:
    _, posting = ids(db)
    path = f"/jobs/{posting}/save?profile=example&city=Hyderabad"
    resp = client.post(path + "&view=row")
    assert (resp.status_code, resp.headers["location"]) == (
        303, "/?profile=example&city=Hyderabad"
    )  # fmt: skip
    resp = client.post(path + "&view=card")
    assert resp.headers["location"] == f"/jobs/{posting}?profile=example&city=Hyderabad"


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({"Sec-Fetch-Site": "same-origin"}, 200),
        ({"Sec-Fetch-Site": "cross-site"}, 403),
        ({"Sec-Fetch-Site": "same-site"}, 403),  # another port on this computer
        ({"Sec-Fetch-Site": "cross-site", "Origin": "http://127.0.0.1"}, 403),
        ({"Origin": "http://127.0.0.1"}, 200),  # a browser without Sec-Fetch-Site
        ({"Origin": "https://evil.example.com"}, 403),
        ({"Origin": "null"}, 403),
        ({}, 403),
    ],
)
def test_other_websites_cannot_press_the_buttons(
    db: Engine, client: TestClient, headers: dict[str, str], status: int
) -> None:
    _, posting = ids(db)
    del client.headers["Sec-Fetch-Site"]
    resp = client.post(f"/jobs/{posting}/save", headers=HTMX | headers)
    assert resp.status_code == status
    assert state(db)[0] == ("saved" if status == 200 else None)


def test_unknown_jobs_and_actions(db: Engine, client: TestClient) -> None:
    _, posting = ids(db)
    for path in ("/jobs/999/save", "/jobs/abc/save", f"/jobs/{posting}/delete"):
        assert client.post(path).status_code == 404
    assert client.post(f"/jobs/{posting}/save?profile=nobody").status_code == 404
    assert client.get(f"/jobs/{posting}/save").status_code in (404, 405)
    assert state(db) == (None, None)
