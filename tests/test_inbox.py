"""Roles from the board-check inbox (JOB-150). Every company and role here is made up."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from procrastinate.testing import InMemoryConnector
from pydantic import ValidationError
from sqlalchemy import Engine, delete, select, text, update
from sqlalchemy.orm import Session

from jobops import inbox, ingest, worker
from jobops.db.models import (
    Application,
    ApplicationEvent,
    EvalLabel,
    InboxRole,
    InboxRun,
    JobNote,
    JobSkill,
    Posting,
    PostingSource,
    Profile,
    Run,
    User,
)
from jobops.decisions import decide
from jobops.inbox import (
    MAX_BYTES,
    BadFile,
    FileResult,
    InboxError,
    board_check,
    import_new,
    parse_file,
    salary_text,
)
from jobops.manual import JobForm, add_job
from jobops.notes import find_note, save_note
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.postings.lifecycle import close_missing
from jobops.profiles import sync_profiles
from jobops.retention import purge
from jobops.scoring.ranking import JobFilter, job_counts, ranked_jobs
from jobops.settings import get_settings
from jobops.users import engine_for
from jobops.web.jobs import jobs_router
from jobops.web.sources import source_text

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 29, 9, 0, tzinfo=UTC)
TOKEN = "made-up-inbox-credential"  # noqa: S105
URL = "https://careers.example.com/jobs/1"


def role(**changes: Any) -> dict[str, Any]:
    return {
        "company": "Example Corp",
        "title": "Site Reliability Engineer",
        "req_id": "R-1",
        "official_url": URL,
        "locations": ["Austin, TX"],
        "salary": {"min": 100000, "max": 120000, "currency": "USD", "period": "year", "note": None},
        "experience": {"min_years": 3, "note": "3 years in operations"},
        "fit": "in_band",
        "status": "live",
        "is_new": True,
        "sponsorship": "unstated",
        "rank": 1,
        "first_seen": "2026-12-20",
        "last_verified": "2026-12-28",
        "deadline": "2027-02-01",
        "why": "Python and Kubernetes",
        "notes": "A made-up note",
        "a_field_of_the_future": {"x": 1},
        **changes,
    }


def run(name: str, *roles: object, at: str = "2026-12-28T09:33:00-06:00", **changes: Any) -> bytes:
    data = {
        "schema_version": 1,
        "run_id": name,
        "generated_at": at,
        "source": "test",
        "profile": "usa",
        "roles": list(roles),
        **changes,
    }
    return json.dumps(data).encode()


class GitHub:
    """The repository, as GitHub's API shows it."""

    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.india: dict[str, bytes] = {}
        self.sizes: dict[str, int] = {}
        self.broken: set[str] = set()
        self.status = 200
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, headers={"Location": "https://evil.example.com/"})
        name = request.url.path.rpartition("/")[2]
        if name.startswith("HEAD:"):
            folder = {"HEAD:runs-usa": self.files, "HEAD:runs-india": self.india}.get(name)
            if folder is None:
                return httpx.Response(404)
            tree = [
                {
                    "path": n,
                    "type": "blob",
                    "sha": n,
                    "size": self.sizes.get(n, len(body)),
                }
                for n, body in folder.items()
            ]
            tree.append({"path": "old", "type": "tree", "sha": "0"})
            return httpx.Response(200, json={"tree": tree, "truncated": False})
        if name in self.broken:
            raise httpx.ConnectError("no network", request=request)
        return httpx.Response(200, content=(self.files | self.india)[name])


@pytest.fixture
def github() -> GitHub:
    return GitHub()


@pytest.fixture
def db(engine: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            s.execute(delete(User).where(User.name != "owner"))
            for table in (Application, EvalLabel, JobNote, Posting, Run, Profile, InboxRun):
                s.execute(delete(table))
            s.commit()

    wipe()
    file = tmp_path / "usa.yaml"
    file.write_text(
        EXAMPLE.read_text(encoding="utf-8").replace("id: example", "id: usa", 1), encoding="utf-8"
    )
    sync_profiles(engine, [file])
    monkeypatch.setenv("JOBOPS_INBOX_ENABLED", "true")
    monkeypatch.setenv("JOBOPS_INBOX_REPO", "someone/inbox")
    monkeypatch.setenv("JOBOPS_INBOX_TOKEN", TOKEN)
    get_settings.cache_clear()
    yield engine
    get_settings.cache_clear()
    wipe()


type Pull = Callable[..., list[FileResult]]


@pytest.fixture
def pull(db: Engine, github: GitHub) -> Pull:
    def go(**options: Any) -> list[FileResult]:
        transport = httpx.MockTransport(github)
        return import_new(db, transport=transport, clock=lambda: NOW, **options)

    return go


def counts(result: FileResult) -> tuple[int, int, int, int, int]:
    c = result.counts
    return c.received, c.inserted, c.updated, c.closed, c.skipped


def profile_id(engine: Engine) -> int:
    with Session(engine) as s:
        return s.scalars(select(Profile.id).where(Profile.slug == "usa")).one()


def owner_id(engine: Engine) -> int:
    with Session(engine) as s:
        return s.scalars(select(User.id).where(User.name == "owner")).one()


def posting(engine: Engine) -> Posting:
    with Session(engine) as s:
        return s.scalars(select(Posting)).one()


def stages(engine: Engine) -> dict[str, str]:
    with Session(engine) as s:
        rows = s.execute(
            select(Posting.title, Application.state).join(
                Application, Application.posting_id == Posting.id
            )
        )
        return {title: state for title, state in rows}


def found_ids(engine: Engine, profile: int | None = None) -> dict[int, str]:
    """The list "From inbox"."""
    wanted = JobFilter(show="found")
    jobs = ranked_jobs(engine, profile or profile_id(engine), wanted, NOW, 1, 50).jobs
    return {job.posting_id: job.title for job in jobs}


def found(engine: Engine, profile: int | None = None) -> list[str]:
    return sorted(found_ids(engine, profile).values())


def snapshot(engine: Engine) -> list[str]:
    tables = (Posting, PostingSource, Application, ApplicationEvent, InboxRole, InboxRun, EvalLabel)
    with engine.connect() as conn:
        return [
            row
            for table in tables
            for row in sorted(
                conn.scalars(text(f"SELECT to_jsonb(t)::text FROM {table.__tablename__} t"))  # noqa: S608
            )
        ]


# --- a good file ------------------------------------------------------------------------


def test_a_new_role_is_shown_and_not_saved(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["2026-12-28-morning.json"] = run("m", role())
    (result,) = pull()
    assert (result.run_id, result.problem, counts(result)) == ("m", None, (1, 1, 0, 0, 0))
    job = posting(db)
    assert (job.status, job.apply_url, job.experience_min) == ("new", URL, 3)
    assert job.locations == ["Austin, TX, United States"]
    assert (found(db), stages(db)) == (["Site Reliability Engineer"], {})
    with Session(db) as s:
        assert s.scalars(select(EvalLabel)).all() == []  # nobody judged it yet
        stored = s.scalars(select(InboxRun)).one()
        assert (stored.run_id, stored.received, stored.inserted) == ("m", 1, 1)

    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    client = TestClient(app, base_url="http://127.0.0.1")
    card = client.get(f"/jobs/{job.id}?profile=usa").text
    drawer = client.get(f"/jobs/{job.id}/drawer?profile=usa").text
    opened = client.get(f"/?profile=usa&job={job.id}").text
    for page in (card, drawer, opened):
        assert "In band" in page
        assert "Python and Kubernetes" in page
        assert "USD 100,000 to 120,000 per year" in page
        assert "Sponsorship: Not stated" in page
    assert "Added by you" not in card
    assert "Site Reliability Engineer" in client.get("/?profile=usa&show=found").text
    assert "No saved jobs yet" in client.get("/?profile=usa&show=saved").text
    assert "Site Reliability Engineer" not in client.get("/tracker?profile=usa").text
    decide(db, profile_id(db), job.id, "save", NOW)
    tracker = client.get("/tracker?profile=usa").text
    assert "Site Reliability Engineer" in tracker and "In band" in tracker
    assert "In band" in client.get("/tracker?profile=usa&view=board").text


def test_every_page_says_where_a_job_is_from(db: Engine, github: GitHub, pull: Pull) -> None:
    same = {"title": "Site Reliability Engineer", "locations": ("Austin, TX, United States",)}
    store_postings(db, [board_job(external_id="R-1", **same)])
    github.files["a.json"] = run("a", role(), role(title="DevOps Engineer", req_id="R-2"))
    pull()
    with Session(db) as s:
        ids = dict(s.execute(select(Posting.title, Posting.id)).all())
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    client = TestClient(app, base_url="http://127.0.0.1")

    def shown(path: str) -> list[str]:
        """The sources on a page, in the order of the jobs."""
        page = client.get(path)
        assert page.status_code == 200
        return re.findall(r"Found on: </span>([^<]*)<", page.text)

    both, inbox = "Greenhouse, Inbox", "Inbox"
    assert sorted(shown("/?profile=usa&show=found")) == [both, inbox]
    for job in ids.values():
        decide(db, profile_id(db), job, "save", NOW)
    for path in (
        "/?profile=usa&show=saved",
        "/tracker?profile=usa",
        "/tracker?profile=usa&view=board",
    ):
        assert sorted(shown(path)) == [both, inbox], path
    for title, source in {"Site Reliability Engineer": both, "DevOps Engineer": inbox}.items():
        assert shown(f"/jobs/{ids[title]}?profile=usa") == [source]
        assert f"· {source}</p>" in client.get(f"/jobs/{ids[title]}/drawer?profile=usa").text
    listed = client.get(f"/jobs/{ids['Site Reliability Engineer']}?profile=usa").text
    listed = listed.partition("Where it is listed")[2]
    assert ">Inbox</a>" in listed and ">Greenhouse</a>" in listed


def test_a_role_is_in_the_list_of_its_country(
    db: Engine, github: GitHub, pull: Pull, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JOBOPS_REGIONS", '["india", "us"]')
    get_settings.cache_clear()
    places = {
        "American": ["Austin, TX"],
        "Indian": ["Hyderabad, India"],
        "Both": ["Austin, TX", "Remote, India"],
        "Nowhere": [],
    }
    roles = [
        role(title=f"{name} Engineer", req_id=name, official_url=f"{URL}{name}", locations=found)
        for name, found in places.items()
    ]
    github.files["a.json"] = run("a", *roles)
    pull()
    mine = profile_id(db)

    def listed(region: str, show: Any) -> set[str]:
        page = ranked_jobs(db, mine, JobFilter(region=region, show=show), NOW, 1, 50)
        return {job.title.partition(" ")[0] for job in page.jobs}

    wanted = {"us": {"American", "Both", "Nowhere"}, "india": {"Indian", "Both"}}
    for region, names in wanted.items():
        assert listed(region, None) == listed(region, "found") == names
        assert job_counts(db, mine, NOW, region).found == len(names)
    with Session(db) as s:
        jobs = {p.title: p.id for p in s.scalars(select(Posting))}
    decide(db, mine, jobs["Indian Engineer"], "applied", NOW)
    assert listed("india", "applied") == {"Indian"} and listed("us", "applied") == set()


@pytest.mark.parametrize(
    ("sources", "text"),
    [
        (("lever",), "Lever"),
        (("sitemap",), "Company site"),
        (("manual", "ashby"), "Added by you, Ashby"),
        ((), ""),
    ],
)
def test_the_names_of_the_sources(sources: tuple[str, ...], text: str) -> None:
    assert source_text(sources) == text


def test_the_same_file_again_changes_nothing(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", role())
    pull()
    before, asked = snapshot(db), len(github.requests)
    assert pull() == []
    assert snapshot(db) == before
    assert len(github.requests) == asked + 1  # only the list


def test_the_same_role_in_a_later_file(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", role())
    pull()
    github.files["b.json"] = run("b", role(), at="2026-12-28T19:33:00-06:00")
    assert counts(pull()[0]) == (1, 0, 0, 0, 0)
    later = role(salary=None, last_verified="2026-12-29", notes="New")
    github.files["c.json"] = run("c", later, at="2026-12-29T01:00:00-06:00")
    assert counts(pull()[0]) == (1, 0, 1, 0, 0)
    found = board_check(db, profile_id(db), posting(db).id)
    assert found is not None
    assert (found.salary, found.last_verified, found.notes) == (None, date(2026, 12, 29), "New")


def test_files_are_read_by_time_and_an_old_one_changes_nothing(
    db: Engine, github: GitHub, pull: Pull
) -> None:
    evening = "2026-12-28T19:33:00-06:00"
    github.files["2026-12-28-evening.json"] = run("e", role(notes="evening"), at=evening)
    github.files["2026-12-28-morning.json"] = run("m", role(notes="morning"))
    assert [r.run_id for r in pull()] == ["m", "e"]
    late = role(notes="late", status="closed")
    github.files["2026-12-27-evening.json"] = run("l", late, at="2026-12-27T19:33:00-06:00")
    assert counts(pull()[0]) == (1, 0, 0, 0, 0)
    found = board_check(db, profile_id(db), posting(db).id)
    assert found is not None and (found.notes, found.status) == ("evening", "live")


def test_a_dry_run_stores_nothing(db: Engine, github: GitHub, pull: Pull) -> None:
    before = snapshot(db)
    github.files["a.json"] = run("a", role())
    github.files["b.json"] = b"{"
    assert {counts(r) for r in pull(dry_run=True)} == {(1, 1, 0, 0, 0), (0, 0, 0, 0, 0)}
    assert snapshot(db) == before


# --- the person's own decisions ---------------------------------------------------------


def test_an_import_never_moves_an_application(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", role())
    pull()
    me, job = profile_id(db), posting(db).id
    decide(db, me, job, "applied", NOW)
    save_note(db, me, job, "my own words", NOW)
    changed = role(notes="other", salary=None)
    github.files["b.json"] = run("b", changed, at="2026-12-28T19:33:00-06:00")
    assert counts(pull()[0]) == (1, 0, 1, 0, 0)
    assert stages(db) == {"Site Reliability Engineer": "applied"}
    assert find_note(db, me, job) == "my own words"


def test_a_closed_role_closes_the_job_and_keeps_the_application(
    db: Engine, github: GitHub, pull: Pull
) -> None:
    github.files["a.json"] = run("a", role())
    pull()
    decide(db, profile_id(db), posting(db).id, "applied", NOW)
    closed = role(status="closed")
    github.files["b.json"] = run("b", closed, at="2026-12-28T19:33:00-06:00")
    assert counts(pull()[0]) == (1, 0, 0, 1, 0)
    assert posting(db).status == "closed"
    assert stages(db) == {"Site Reliability Engineer": "applied"}
    purge(db, now=datetime(2027, 3, 1, tzinfo=UTC))
    assert stages(db) == {"Site Reliability Engineer": "applied"}
    github.files["c.json"] = run("c", role(), at="2026-12-29T01:00:00-06:00")
    pull()
    assert posting(db).status == "reposted"


def test_unverified_changes_nothing(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", role())
    pull()
    unsure = role(status="unverified", last_verified="2026-12-29", notes="blocked")
    github.files["b.json"] = run("b", unsure, at="2026-12-28T19:33:00-06:00")
    assert counts(pull()[0]) == (1, 0, 0, 0, 0)
    found = board_check(db, profile_id(db), posting(db).id)
    assert found is not None
    assert (found.status, found.last_verified) == ("live", date(2026, 12, 28))
    assert posting(db).status == "new"


@pytest.mark.parametrize("action", ["save", "applied", "skip"])
def test_a_new_file_keeps_what_was_decided(
    db: Engine, github: GitHub, pull: Pull, action: Any
) -> None:
    github.files["a.json"] = run("a", role())
    pull()
    assert decide(db, profile_id(db), posting(db).id, action, NOW)
    before = stages(db)
    listed = ["Site Reliability Engineer"] if action == "save" else []
    assert found(db) == listed
    github.files["b.json"] = run("b", role(notes="x"), at="2026-12-28T19:33:00-06:00")
    pull()
    assert (found(db), stages(db)) == (listed, before)


@pytest.mark.parametrize("action", ["save", "skip"])
def test_undo_puts_a_job_back_in_the_list(
    db: Engine, github: GitHub, pull: Pull, action: Any
) -> None:
    github.files["a.json"] = run("a", role())
    pull()
    for step in (action, "undo"):
        assert decide(db, profile_id(db), posting(db).id, step, NOW)
    assert (found(db), stages(db)) == (["Site Reliability Engineer"], {})


def test_the_list_has_old_jobs_and_no_closed_ones(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", role(), role(title="Second", req_id="R-2"))
    pull()
    with Session(db) as s:
        s.execute(update(Posting).values(posted_at=datetime(2026, 1, 1, tzinfo=UTC)))
        s.commit()
    assert sorted(found(db)) == ["Second", "Site Reliability Engineer"]
    github.files["b.json"] = run("b", role(status="closed"), at="2026-12-28T19:33:00-06:00")
    pull()
    assert found(db) == ["Second"]


def test_the_tile_stays_once_there_were_jobs(db: Engine, github: GitHub, pull: Pull) -> None:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    client = TestClient(app, base_url="http://127.0.0.1")
    assert "tile-found" not in client.get("/?profile=usa").text
    store_postings(db, [board_job(external_id="R-5", title="From a board")])
    github.files["a.json"] = run("a", role())
    pull()
    page = client.get("/?profile=usa").text
    assert "<span>From inbox</span> <b>1</b>" in page and "<span>Saved</span> <b>0</b>" in page
    page = client.get("/?profile=usa&show=found").text
    assert "<b>1</b> open job from the inbox" in page and "From a board" not in page
    decide(db, profile_id(db), next(iter(found_ids(db))), "save", NOW)
    page = client.get("/?profile=usa").text
    labels = re.findall(r"<span>([^<]+)</span> <b>(\d+)</b>", page)
    assert [name for name, _ in labels] == [
        "New today", "From inbox", "Saved", "Applied", "Interviews"
    ]  # fmt: skip
    assert dict(labels)["From inbox"] == "1" and dict(labels)["Saved"] == "1"
    with Session(db) as s:
        s.execute(update(Posting).values(status="closed"))
        s.commit()
    assert "<span>From inbox</span> <b>0</b>" in client.get("/?profile=usa").text
    assert "No open jobs from the inbox" in client.get("/?profile=usa&show=found").text


def test_a_skipped_job_counts_and_is_not_shown(db: Engine, github: GitHub, pull: Pull) -> None:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    client = TestClient(app, base_url="http://127.0.0.1")
    github.files["a.json"] = run("a", role(), role(title="Second", req_id="R-2"))
    pull()
    first, second = found_ids(db)
    decide(db, profile_id(db), first, "skip", NOW)
    page = client.get("/?profile=usa&show=found").text
    assert "<b>2</b> open jobs from the inbox" in page and "1 skipped, not shown" in page
    assert f'id="job-{second}"' in page and f'id="job-{first}"' not in page
    decide(db, profile_id(db), second, "skip", NOW)
    page = client.get("/?profile=usa").text
    assert "<span>From inbox</span> <b>2</b>" in page
    assert "You already skipped all 2 of these jobs" in page


def test_a_role_that_starts_closed_is_not_shown(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", role(status="closed"))
    assert counts(pull()[0]) == (1, 1, 0, 0, 0)
    assert (posting(db).status, found(db), stages(db)) == ("closed", [], {})


# --- jobs that JobOps knows already -----------------------------------------------------


def board_job(**changes: Any) -> NormalizedPosting:
    values: dict[str, Any] = {
        "source": "greenhouse",
        "external_id": "R-1",
        "company": "Example Corp Inc.",
        "title": "SRE, Platform",
        "locations": ("Dallas, TX, United States",),
        "skills": ("Go",),
        "description_text": "The whole description.",
        "apply_url": "https://boards.example.com/1",
        **changes,
    }
    return NormalizedPosting(**values)


def test_a_role_joins_the_boards_posting(db: Engine, github: GitHub, pull: Pull) -> None:
    store_postings(db, [board_job()])
    github.files["a.json"] = run("a", role())
    pull()
    job = posting(db)
    assert (job.title, job.skills, job.experience_min) == ("SRE, Platform", ["Go"], None)
    assert found(db) == ["SRE, Platform"]
    closed = role(status="closed")
    github.files["b.json"] = run("b", closed, at="2026-12-28T19:33:00-06:00")
    pull()
    assert posting(db).status == "closed"


def test_the_number_of_another_company_is_not_the_same_job(
    db: Engine, github: GitHub, pull: Pull
) -> None:
    store_postings(db, [board_job(company="Other")])
    github.files["a.json"] = run("a", role())
    pull()
    assert found(db) == ["Site Reliability Engineer"]


def test_one_of_two_roles_with_one_posting_closes(db: Engine, github: GitHub, pull: Pull) -> None:
    second = role(req_id="R-2", official_url="https://careers.example.com/jobs/2")
    github.files["a.json"] = run("a", role(), second)
    assert counts(pull()[0]) == (2, 2, 0, 0, 0)
    assert posting(db).status == "new"
    one = role(status="closed")
    github.files["b.json"] = run("b", one, second, at="2026-12-28T19:33:00-06:00")
    assert counts(pull()[0]) == (2, 0, 0, 1, 0)
    assert posting(db).status == "new"


def test_another_opening_on_a_board_keeps_the_posting_open(
    db: Engine, github: GitHub, pull: Pull
) -> None:
    same = {"title": "Site Reliability Engineer", "locations": ("Austin, TX, United States",)}
    store_postings(db, [board_job(external_id="R-9", **same)])
    github.files["a.json"] = run("a", role(status="closed"))
    pull()
    assert posting(db).status == "new"


def test_board_runs_leave_the_roles_alone(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", role(locations=[]))
    pull()
    with Session(db) as s:
        s.add(row := Run(trigger="manual"))
        s.commit()
        run_id = row.id
    close_missing(db, run_id, {"greenhouse": {"Example Corp"}})
    assert posting(db).status == "new"


def test_only_the_person_of_the_profile_sees_it(db: Engine, github: GitHub, pull: Pull) -> None:
    with Session(db) as s:
        s.add(other := User(name="bela"))
        s.commit()
        bela = other.id
    github.files["a.json"] = run("a", role())
    pull()
    me, job = profile_id(db), posting(db).id
    for user, sees in ((owner_id(db), True), (bela, False)):
        mine = engine_for(db, user)
        assert (board_check(mine, me, job) is not None) == sees
        with Session(mine) as s:
            assert (s.scalar(select(Posting.id)) is not None) == sees


def test_a_job_that_someone_else_added_by_hand(db: Engine, github: GitHub, pull: Pull) -> None:
    with Session(db) as s:
        s.add(other := User(name="bela"))
        s.commit()
        bela = other.id
    values = {"title": "Site Reliability Engineer", "company": "Example Corp"}
    form = JobForm.from_values({**values, "location": "Austin, TX", "description": "Run it. " * 20})
    add_job(db, form, NOW, bela)
    github.files["a.json"] = run("a", role())
    pull()
    with Session(engine_for(db, owner_id(db))) as s:
        assert s.scalars(select(PostingSource.source)).all() == ["inbox"]
    assert posting(db).description_text is not None


# --- roles without a number -------------------------------------------------------------


def test_without_a_number_the_link_tells(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", role(req_id=None))
    pull()
    github.files["b.json"] = run("b", role(notes="numbered"), at="2026-12-28T19:33:00-06:00")
    assert counts(pull()[0]) == (1, 0, 1, 0, 0)
    found = board_check(db, profile_id(db), posting(db).id)
    assert found is not None and found.req_id == "R-1"


def test_two_roles_can_share_a_search_page(db: Engine, github: GitHub, pull: Pull) -> None:
    first, other = role(req_id=None), role(req_id=None, title="Data Engineer")
    respelled = role(req_id=None, title="data  ENGINEER")
    github.files["a.json"] = run("a", first, other, respelled)
    assert counts(pull()[0]) == (3, 2, 0, 0, 1)
    closed = {**respelled, "status": "closed"}
    third = role(req_id=None, title="Platform Engineer")
    github.files["b.json"] = run("b", first, closed, third, at="2026-12-28T19:33:00-06:00")
    assert counts(pull()[0]) == (3, 1, 0, 1, 0)
    with Session(db) as s:
        rows = s.execute(select(Posting.title, Posting.status))
        assert {title: status for title, status in rows} == {
            "Site Reliability Engineer": "new",
            "Data Engineer": "closed",
            "Platform Engineer": "new",
        }


# --- descriptions -----------------------------------------------------------------------

EVENING = "2026-12-28T19:33:00-06:00"
NEXT_DAY = "2026-12-29T01:00:00-06:00"


def test_a_description_is_read_and_shown_as_text(db: Engine, github: GitHub, pull: Pull) -> None:
    words = "You run Kubernetes.\n<script>alert(1)</script> & <b>Terraform</b>\nFully remote role."
    github.files["a.json"] = run("a", role(description=words, experience=None))
    pull()
    job = posting(db)
    assert job.description_text == words
    assert "<script" not in (job.description_html or "")
    assert {"Kubernetes", "Terraform"} <= set(job.skills)
    with Session(db) as s:
        assert "Kubernetes" in s.scalars(select(JobSkill.skill)).all()
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    page = TestClient(app, base_url="http://127.0.0.1").get(f"/jobs/{job.id}?profile=usa").text
    assert "You run Kubernetes." in page
    assert "&lt;script&gt;alert(1)" in page and "<script>alert(1)" not in page


def test_a_description_that_comes_later_or_changes(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", role())
    pull()
    decide(db, profile_id(db), posting(db).id, "applied", NOW)
    assert posting(db).description_text is None
    github.files["b.json"] = run("b", role(description="Kubernetes, 9 years"), at=EVENING)
    assert counts(pull()[0]) == (1, 0, 1, 0, 0)
    job = posting(db)
    assert (job.description_text, job.skills) == ("Kubernetes, 9 years", ["Kubernetes", "SRE"])
    assert job.experience_min == 3  # the role's own field says it, not the text
    with Session(db) as s:
        assert "Kubernetes" in s.scalars(select(JobSkill.skill)).all()

    at = "2026-12-28T20:33:00-06:00"
    github.files["c.json"] = run("c", role(description=None), at=at)
    github.files["d.json"] = run("d", role(description=" "), at=at)
    assert [counts(r) for r in pull()] == [(1, 0, 0, 0, 0)] * 2
    assert posting(db).description_text == "Kubernetes, 9 years"

    github.files["e.json"] = run("e", role(description="Terraform"), at=NEXT_DAY)
    assert counts(pull()[0]) == (1, 0, 1, 0, 0)
    job = posting(db)
    assert (job.description_text, job.skills) == ("Terraform", ["SRE", "Terraform"])
    assert stages(db) == {"Site Reliability Engineer": "applied"}


def test_a_late_file_only_fills_in_a_missing_description(
    db: Engine, github: GitHub, pull: Pull
) -> None:
    github.files["b.json"] = run("b", role(notes="evening"), at=EVENING)
    pull()
    late = role(notes="late", status="closed", description="The only text")
    github.files["a.json"] = run("a", late)
    assert counts(pull()[0]) == (1, 0, 1, 0, 0)
    github.files["c.json"] = run("c", {**late, "description": "Older text"})
    assert counts(pull()[0]) == (1, 0, 0, 0, 0)
    job = posting(db)
    assert (job.description_text, job.status) == ("The only text", "new")
    found = board_check(db, profile_id(db), job.id)
    assert found is not None and (found.notes, found.status) == ("evening", "live")


def test_a_second_role_brings_the_missing_description(
    db: Engine, github: GitHub, pull: Pull
) -> None:
    second = role(req_id="R-2", official_url=URL + "2", description="From the second")
    github.files["a.json"] = run("a", role(), second)
    assert counts(pull()[0]) == (2, 2, 0, 0, 0)
    assert posting(db).description_text == "From the second"


@pytest.mark.parametrize("stored", ["The whole description.", None])
def test_a_boards_posting_keeps_its_own_text(
    db: Engine, github: GitHub, pull: Pull, stored: str | None
) -> None:
    store_postings(db, [board_job(description_text=stored)])
    github.files["a.json"] = run("a", role(description="Ours, with Terraform. " * 9))
    pull()
    github.files["b.json"] = run("b", role(description="Ours again. " * 9), at=EVENING)
    assert counts(pull()[0]) == (1, 0, 0, 0, 0)
    assert (posting(db).description_text, posting(db).skills) == (stored, ["Go"])


def test_a_description_may_have_20000_characters(db: Engine, github: GitHub, pull: Pull) -> None:
    long = role(req_id="R-2", title="Too long", description="x" * 20_001)
    github.files["a.json"] = run("a", role(description="\u00e9" * 20_000), long)
    (result,) = pull()
    assert counts(result) == (2, 1, 0, 0, 1)
    assert result.problems[0].startswith("role 2: description")
    assert len(posting(db).description_text or "") == 20_000


def test_a_file_of_almost_5_mib_is_imported(db: Engine, github: GitHub, pull: Pull) -> None:
    body = run("a", role(), padding="x" * (5 * 2**20 - 2000))
    assert 5 * 2**20 - 2000 < len(body) <= MAX_BYTES == 5 * 2**20
    github.files["a.json"] = body
    assert counts(pull()[0]) == (1, 1, 0, 0, 0)


# --- bad roles and bad files ------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        *({k: None} for k in ("company", "title", "official_url", "fit", "status")),
        {"last_verified": None},
        {"company": " "},
        {"title": "x" * 301},
        {"title": "nul \x00"},
        {"notes": "half \ud800"},
        {"description": "nul \x00"},
        {"description": ["text"]},
        {"official_url": "javascript:alert(1)"},
        {"official_url": "https://user@example.com/"},
        {"official_url": "https://[bad"},
        {"fit": "great"},
        {"status": "open"},
        {"last_verified": 20261228},
        {"last_verified": "2026-02-30"},
        {"rank": "1"},
        {"rank": 10**30},
        {"req_id": 5},
        {"salary": {"min": -1}},
        {"experience": {"min_years": 1000}},
        {"locations": "Austin"},
    ],
    ids=str,
)
def test_a_bad_role_is_skipped_and_the_others_count(
    db: Engine, github: GitHub, pull: Pull, bad: dict[str, Any]
) -> None:
    good = role(title="Good", req_id="R-2", official_url=URL + "2")
    github.files["a.json"] = run("a", role(**bad), "not a role", good)
    (result,) = pull()
    assert counts(result) == (3, 1, 0, 0, 2)
    assert result.problems[0].startswith(f"role 1: {next(iter(bad))}")
    assert found(db) == ["Good"]


def test_missing_optional_fields_are_empty(db: Engine, github: GitHub, pull: Pull) -> None:
    needed = ("company", "title", "official_url", "fit", "status", "last_verified")
    github.files["a.json"] = run("a", {k: v for k, v in role().items() if k in needed})
    assert counts(pull()[0]) == (1, 1, 0, 0, 0)


def test_the_same_role_twice_in_a_file(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", role(), role(company="Example Corp, Inc."))
    assert counts(pull()[0]) == (2, 1, 0, 0, 1)


BAD_FILES = {
    "broken": b'{"schema_version": 1, "roles": [',
    "nan": run("x").replace(b'"roles": []', b'"roles": [NaN]'),
    "not text": b"\xff\xfe",
    "deep": b"[" * 200_000,
    "a list": b"[]",
    "version 2": run("x", role(), schema_version=2),
    "version true": run("x", role(), schema_version=True),
    "no version": run("x", role(), schema_version=None),
    "no run id": run("x", role(), run_id=None),
    "other profile": run("x", role(), profile="india"),
    "no zone": run("x", role(), at="2026-12-28T09:33:00"),
    "future": run("x", role(), at="2027-12-28T09:33:00Z"),
    "no roles": run("x", roles=None),
    "too many roles": run("x", *[role(req_id=str(n)) for n in range(501)]),
    "too large": run("x", role(), padding="x" * MAX_BYTES),
}


@pytest.mark.parametrize("name", BAD_FILES)
def test_a_bad_file_is_rejected_whole(name: str) -> None:
    with pytest.raises(BadFile):
        parse_file(BAD_FILES[name], "usa", NOW)


def test_bad_files_do_not_stop_the_next(
    db: Engine, github: GitHub, pull: Pull, caplog: pytest.LogCaptureFixture
) -> None:
    for name in ("broken", "version 2", "too large", "too many roles"):
        github.files[f"{name.replace(' ', '-')}.json"] = BAD_FILES[name]
    github.files["z.json"] = run("z", role())
    results = {r.path: r for r in pull()}
    assert counts(results["runs-usa/z.json"]) == (1, 1, 0, 0, 0)
    assert sum(r.problem is not None for r in results.values()) == 4
    alerts = [r for r in caplog.records if getattr(r, "alert", None) == "inbox"]
    assert len(alerts) == 4 and all(r.levelno == logging.ERROR for r in alerts)
    assert found(db) == ["Site Reliability Engineer"]

    assert pull() == []  # rejected files are not read every hour
    github.files["broken.json"] = run("mended", role(req_id="R-5", title="Mended"))
    assert {r.path for r in pull(retry=True) if not r.problem} == {"runs-usa/broken.json"}


def test_a_large_file_is_not_downloaded(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", role())
    github.sizes["a.json"] = MAX_BYTES + 1
    assert pull()[0].problem is not None
    assert len(github.requests) == 1


def test_a_run_id_counts_once(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", role())
    github.files["copy.json"] = run("a", role(title="Other", req_id="R-7"))
    assert [r.problem is None for r in pull()] == [True, False]
    assert found(db) == ["Site Reliability Engineer"]


def test_a_file_that_was_not_read_is_tried_again(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", role())
    github.files["b.json"] = run("b", role(req_id="R-2", title="Second"))
    github.broken = {"a.json"}
    assert {r.path: r.problem is None for r in pull()} == {
        "runs-usa/a.json": False,
        "runs-usa/b.json": True,
    }
    github.broken = set()
    assert [r.path for r in pull()] == ["runs-usa/a.json"]


# --- the connection ---------------------------------------------------------------------


@pytest.mark.parametrize("status", [302, 401, 404, 500])
def test_a_failed_pull_is_an_alert_without_the_token(
    db: Engine, github: GitHub, pull: Pull, caplog: pytest.LogCaptureFixture, status: int
) -> None:
    caplog.set_level(logging.DEBUG)
    github.status = status
    with pytest.raises(InboxError, match=str(status)) as failed:
        pull()
    assert "ALERT inbox" in caplog.text
    assert TOKEN not in caplog.text + str(failed.value)
    assert TOKEN not in repr(get_settings())
    assert len(github.requests) == 1  # a redirect is not followed


def test_the_token_goes_to_github_in_a_header(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", role())
    pull()
    assert {r.url.host for r in github.requests} == {"api.github.com"}
    assert {r.method for r in github.requests} == {"GET"}
    assert all(r.headers["Authorization"] == f"Bearer {TOKEN}" for r in github.requests)
    assert all(TOKEN not in str(r.url) for r in github.requests)


def test_it_reads_the_folder_of_its_profile(
    db: Engine, github: GitHub, pull: Pull, monkeypatch: pytest.MonkeyPatch
) -> None:
    pull()
    assert github.requests[-1].url.path.endswith("/git/trees/HEAD:runs-usa")
    for bad in ("a/b?c", "../usa", "usa,", "usa=", "=usa", ""):
        monkeypatch.setenv("JOBOPS_INBOX_PROFILE", bad)
        get_settings.cache_clear()
        with pytest.raises(ValidationError):
            get_settings()


# --- two folders ------------------------------------------------------------------------


@pytest.fixture
def two(db: Engine, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[int, int]:
    """The profile usa of the owner, and bela's profile, which gets ``runs-india``."""
    file = tmp_path / "bela-in.yaml"
    file.write_text(
        EXAMPLE.read_text(encoding="utf-8").replace("id: example", "id: bela-in", 1),
        encoding="utf-8",
    )
    with Session(db) as s:
        s.add(User(name="bela"))
        s.commit()
    sync_profiles(db, [file], "bela")
    monkeypatch.setenv("JOBOPS_INBOX_PROFILE", "usa, india=bela-in")
    get_settings.cache_clear()
    with Session(db) as s:
        ids = dict(s.execute(select(Profile.slug, Profile.id)).all())
    return ids["usa"], ids["bela-in"]


def test_each_folder_goes_to_its_own_profile(
    db: Engine, github: GitHub, pull: Pull, two: tuple[int, int]
) -> None:
    usa, india = two
    both = role(title="In both", req_id="R-9", official_url=URL + "9")
    github.files["a.json"] = run("a", role(), both)
    github.india["india-a.json"] = run("india-a", role(title="Other", req_id="R-2"), both)
    github.india["india-a.json"] = github.india["india-a.json"].replace(b'"usa"', b'"india"')
    assert {r.path: counts(r)[1] for r in pull()} == {
        "runs-usa/a.json": 2,
        "runs-india/india-a.json": 2,
    }
    assert found(db, usa) == found(db, india) == ["In both", "Other", "Site Reliability Engineer"]
    with Session(db) as s:
        users = dict(s.execute(select(User.name, User.id)).all())
    for name in ("owner", "bela"):
        with Session(engine_for(db, users[name])) as s:
            assert len(s.scalars(select(Posting.title)).all()) == 3  # the jobs are for both
            assert len(s.scalars(select(InboxRole.id)).all()) == 2
    assert pull() == []


def test_a_file_in_the_wrong_folder_is_rejected(
    db: Engine, github: GitHub, pull: Pull, two: tuple[int, int]
) -> None:
    github.india["a.json"] = run("a", role())  # it says usa
    github.files["b.json"] = run("b", role(), profile="india")
    github.files["c.json"] = run("c", role(), profile="bela-in")
    assert ["another profile than its folder" in (r.problem or "") for r in pull()] == [True] * 3
    assert found(db, two[0]) == found(db, two[1]) == []


def test_a_folder_that_is_not_there_does_not_stop_the_other(
    db: Engine,
    github: GitHub,
    pull: Pull,
    two: tuple[int, int],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("JOBOPS_INBOX_PROFILE", "gone=usa,nobody,india=bela-in")
    get_settings.cache_clear()
    github.india["a.json"] = run("a", role(), profile="india")
    gone, nobody, good = pull()
    assert (gone.path, gone.problem) == ("runs-gone", "GitHub answered HTTP 404")
    assert nobody.path == "runs-nobody" and "no profile" in (nobody.problem or "")
    assert counts(good) == (1, 1, 0, 0, 0)
    assert found(db, two[1]) == ["Site Reliability Engineer"]
    assert sum(getattr(r, "alert", None) == "inbox" for r in caplog.records) == 2


def seen_by(engine: Engine, user: str, profile: int, region: str | None = None) -> set[str]:
    """The jobs under "From inbox", as this person's own requests see them."""
    with Session(engine) as s:
        user_id = s.scalars(select(User.id).where(User.name == user)).one()
    mine = engine_for(engine, user_id)
    page = ranked_jobs(mine, profile, JobFilter(show="found", region=region), NOW, 1, 50)
    assert job_counts(mine, profile, NOW, region).found == len(page.jobs) + page.hidden
    return {job.title for job in page.jobs}


@pytest.fixture
def shared(
    github: GitHub, pull: Pull, two: tuple[int, int], monkeypatch: pytest.MonkeyPatch
) -> tuple[int, int]:
    """A job in each folder, imported for both people."""
    monkeypatch.setenv("JOBOPS_REGIONS", '["india", "us"]')
    get_settings.cache_clear()
    indian = role(title="Indian", req_id="R-2", official_url=URL + "2", locations=["Pune, India"])
    github.files["a.json"] = run("a", role(title="American"))
    github.india["b.json"] = run("b", indian, profile="india")
    pull()
    return two


def test_everyone_the_inbox_is_for_sees_all_its_jobs(db: Engine, shared: tuple[int, int]) -> None:
    for user, profile in zip(("owner", "bela"), shared, strict=True):
        assert seen_by(db, user, profile) == {"American", "Indian"}
        assert seen_by(db, user, profile, "us") == {"American"}
        assert seen_by(db, user, profile, "india") == {"Indian"}
    with Session(db) as s:
        s.add(User(name="carl"))
        s.commit()
        carl = s.scalars(select(User.id).where(User.name == "carl")).one()
    with Session(engine_for(db, carl)) as s:  # not named in the setting
        assert s.scalars(select(PostingSource.id)).all() == []


def test_what_one_person_does_is_not_shared(db: Engine, shared: tuple[int, int]) -> None:
    usa, bela = shared
    with Session(db) as s:
        jobs = {p.title: p.id for p in s.scalars(select(Posting))}
    decide(db, usa, jobs["American"], "save", NOW)
    decide(db, usa, jobs["Indian"], "skip", NOW)
    assert seen_by(db, "owner", usa) == {"American"}  # still an open job
    assert seen_by(db, "bela", bela) == {"American", "Indian"}
    for region in (None, "us", "india"):  # and the numbers are the same for both (JOB-163)
        one, two = (job_counts(db, profile, NOW, region) for profile in shared)
        assert (one.new, one.found) == (two.new, two.found)
        one, two = (
            ranked_jobs(db, profile, JobFilter(region=region), NOW, 1, 50) for profile in shared
        )
        assert (one.total, one.matching) == (two.total, two.matching)
    assert job_counts(db, usa, NOW).saved == 1 and job_counts(db, bela, NOW).saved == 0
    with Session(db) as s:
        theirs = select(Application.id).where(Application.profile_id == bela)
        assert s.scalars(theirs).all() == []
    # What the check says was written for the person of the folder
    assert board_check(db, usa, jobs["American"]) and not board_check(db, bela, jobs["American"])
    assert board_check(db, bela, jobs["Indian"]) and not board_check(db, usa, jobs["Indian"])


def test_sharing_again_changes_nothing(
    db: Engine, github: GitHub, pull: Pull, shared: tuple[int, int]
) -> None:
    query = select(PostingSource.external_id, PostingSource.added_by).order_by(PostingSource.id)
    with Session(db) as s:
        before = s.execute(query).all()
    assert len(before) == 4
    # The other person's own file has the job too: still one job, and one listing each
    github.india["c.json"] = run("c", role(title="American"), profile="india", at=EVENING)
    pull()
    pull()
    with Session(db) as s:
        assert s.execute(query).all() == before
        assert len(s.scalars(select(Posting.id)).all()) == 2


def test_jobs_from_before_are_shared_too(
    db: Engine, pull: Pull, github: GitHub, shared: tuple[int, int]
) -> None:
    with Session(db) as s:  # as it was: one listing, for the person of the folder
        owner = s.scalars(select(User.id).where(User.name == "owner")).one()
        american = select(Posting.id).where(Posting.title == "American").scalar_subquery()
        theirs = PostingSource.posting_id == american, PostingSource.added_by != owner
        s.execute(delete(PostingSource).where(*theirs))
        s.commit()
    assert seen_by(db, "bela", shared[1]) == {"Indian"}
    assert pull() == []  # no new file is needed
    assert seen_by(db, "bela", shared[1]) == {"American", "Indian"}


def test_a_closed_role_is_gone_for_everyone(
    db: Engine, github: GitHub, pull: Pull, shared: tuple[int, int]
) -> None:
    board = {"title": "American", "locations": ("Austin, TX, United States",)}
    store_postings(db, [board_job(external_id="B-7", **board)])  # it stays open there
    github.files["c.json"] = run("c", role(title="American", status="closed"), at=EVENING)
    pull()
    with Session(db) as s:
        job = s.scalars(select(Posting).where(Posting.title == "American")).one()
        assert job.status != "closed"
    for user, profile in zip(("owner", "bela"), shared, strict=True):
        assert seen_by(db, user, profile) == {"Indian"}


@pytest.mark.parametrize("places", [None, [], ["Remote"], ["Anywhere"]])
def test_a_role_without_a_country_is_in_that_of_its_folder(
    db: Engine, github: GitHub, pull: Pull, shared: tuple[int, int], places: list[str] | None
) -> None:
    for folder, files, name in (("usa", github.files, "x"), ("india", github.india, "y")):
        some = role(title=f"Some {folder}", req_id=name, official_url=URL + name, locations=places)
        files[f"{name}.json"] = run(name, some, profile=folder, at=EVENING)
    pull()
    assert seen_by(db, "owner", shared[0], "us") == {"American", "Some usa"}
    assert seen_by(db, "bela", shared[1], "us") == {"American", "Some usa"}
    assert seen_by(db, "owner", shared[0], "india") == {"Indian", "Some india"}


def test_a_place_that_comes_later_is_used(
    db: Engine, github: GitHub, pull: Pull, shared: tuple[int, int]
) -> None:
    github.files["x.json"] = run("x", role(title="Later", req_id="x", locations=[]))
    pull()
    both = role(title="Later", req_id="x", locations=["Austin, TX", "Pune, India"])
    github.files["y.json"] = run("y", both, at=EVENING)
    pull()
    assert seen_by(db, "owner", shared[0], "india") == {"Indian", "Later"}
    assert seen_by(db, "owner", shared[0], "us") == {"American", "Later"}


# --- the same job on another site -------------------------------------------------------

COPY = role(
    req_id=None, official_url="https://jobs.example.org/77", title="site reliability engineer "
)


def test_another_link_to_a_job_is_the_same_job(db: Engine, github: GitHub, pull: Pull) -> None:
    github.files["a.json"] = run("a", {**COPY, "description": "The copy"})
    pull()
    github.files["b.json"] = run("b", role(description="The original"), at=EVENING)
    assert counts(pull()[0]) == (1, 0, 1, 0, 0)
    job = posting(db)
    assert (job.apply_url, job.description_text) == (URL, "The original")

    # The copy again: the company's own number, link and text stay
    again = {**COPY, "description": "The copy", "notes": "seen again"}
    github.files["c.json"] = run("c", again, at="2026-12-28T20:33:00-06:00")
    assert counts(pull()[0]) == (1, 0, 1, 0, 0)
    gone = {**COPY, "status": "closed"}
    github.files["d.json"] = run("d", gone, at="2026-12-28T21:33:00-06:00")
    assert counts(pull()[0]) == (1, 0, 0, 0, 0)
    job = posting(db)
    assert (job.apply_url, job.description_text, job.status) == (URL, "The original", "new")
    with Session(db) as s:
        known = s.scalars(select(InboxRole)).one()
        assert (known.req_id, known.official_url, known.notes) == ("R-1", URL, "seen again")
    assert len(found(db)) == 1


def test_the_same_title_elsewhere_is_another_job(db: Engine, github: GitHub, pull: Pull) -> None:
    there = {**COPY, "locations": ["Dallas, TX"], "official_url": URL + "8"}
    github.files["a.json"] = run("a", COPY, there, {**COPY, "company": "Another"})
    assert counts(pull()[0]) == (3, 3, 0, 0, 0)


def test_a_copy_of_a_boards_job_is_that_job(db: Engine, github: GitHub, pull: Pull) -> None:
    same = {"title": "Site Reliability Engineer", "locations": ("Austin, TX, United States",)}
    store_postings(db, [board_job(external_id="R-9", **same)])
    me, job = profile_id(db), posting(db).id
    decide(db, me, job, "applied", NOW)
    github.files["a.json"] = run("a", COPY)
    pull()
    assert (posting(db).id, posting(db).apply_url) == (job, "https://boards.example.com/1")
    assert stages(db) == {"Site Reliability Engineer": "applied"}


def test_a_skipped_job_stays_out_under_another_number(
    db: Engine, github: GitHub, pull: Pull
) -> None:
    github.files["a.json"] = run("a", role())
    pull()
    decide(db, profile_id(db), posting(db).id, "skip", NOW)
    assert found(db) == []
    second = role(req_id="R-2", official_url=URL + "2")
    github.files["b.json"] = run("b", second, at=EVENING)
    assert counts(pull()[0]) == (1, 1, 0, 0, 0)
    assert found(db) == []


@pytest.mark.parametrize("missing", ["ENABLED", "TOKEN", "REPO"])
def test_it_is_off_without_all_settings(
    db: Engine, github: GitHub, pull: Pull, monkeypatch: pytest.MonkeyPatch, missing: str
) -> None:
    monkeypatch.delenv(f"JOBOPS_INBOX_{missing}")
    get_settings.cache_clear()
    github.files["a.json"] = run("a", role())
    assert pull() == []
    assert github.requests == []
    with pytest.raises(SystemExit, match="off"):
        ingest.main(["inbox"])


def test_an_unknown_profile_is_an_error(
    db: Engine, github: GitHub, pull: Pull, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JOBOPS_INBOX_PROFILE", "nobody")
    get_settings.cache_clear()
    with pytest.raises(InboxError, match="nobody"):
        pull()


# --- by hand and in the worker ----------------------------------------------------------


def test_the_command(
    db: Engine, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    asked: list[tuple[bool, bool]] = []

    def fake(_engine: Engine, dry_run: bool, retry: bool) -> list[FileResult]:
        asked.append((dry_run, retry))
        done = FileResult(
            "runs-usa/a.json", inbox.Counts(2, 1, 0, 0, 1), "a", problems=("role 2: x",)
        )
        return (
            [done] if dry_run else [done, FileResult("runs-usa/b.json", problem="not valid JSON")]
        )

    monkeypatch.setattr(inbox, "import_new", fake)
    ingest.main(["inbox", "--dry-run"])
    out = capsys.readouterr().out
    assert "runs-usa/a.json: 2 received, 1 inserted, 0 updated, 0 closed, 1 skipped" in out
    assert "skipped role 2: x" in out and "nothing was stored" in out
    with pytest.raises(SystemExit):
        ingest.main(["inbox", "--retry"])
    assert "runs-usa/b.json: not imported: not valid JSON" in capsys.readouterr().out
    assert asked == [(True, False), (False, True)]


@pytest.mark.anyio
async def test_the_worker_carries_on(db: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    def fails(_engine: Engine) -> list[FileResult]:
        raise InboxError("down")

    def works(_engine: Engine) -> list[FileResult]:
        return [FileResult("a", inbox.Counts(inserted=2)), FileResult("b", problem="x")]

    monkeypatch.setattr(worker, "engine", lambda: db)
    monkeypatch.setattr(inbox, "import_new", fails)
    assert await worker.check_inbox(0) == 0
    monkeypatch.setattr(inbox, "import_new", works)
    queue = InMemoryConnector()
    with worker.app.replace_connector(queue):
        assert await worker.check_inbox(0) == 2
    assert [job["task_name"] for job in queue.jobs.values()] == ["links.check"]  # the new jobs


@pytest.mark.anyio
async def test_a_starting_worker_queues_one_import(
    db: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    with worker.app.replace_connector(InMemoryConnector()):
        assert [await worker.maybe_check_inbox() for _ in range(2)] == [True, False]
    monkeypatch.delenv("JOBOPS_INBOX_ENABLED")
    get_settings.cache_clear()
    with worker.app.replace_connector(InMemoryConnector()):
        assert not await worker.maybe_check_inbox()
    registry: Any = worker.app.periodic_registry
    crons = {(task.cron, str(task.tzinfo)) for task in registry.periodic_tasks.values()}
    assert ("45 * * * *", "America/Chicago") in crons


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.parametrize(
    ("salary", "shown"),
    [
        (None, ""),
        ({"min": 1000, "max": 1000, "currency": "USD"}, "USD 1,000"),
        ({"min": 1000, "max": None, "period": "year", "note": "base"}, "1,000 per year (base)"),
        ({"note": "not published"}, "not published"),
    ],
)
def test_salary_text(salary: dict[str, Any] | None, shown: str) -> None:
    assert salary_text(salary) == shown
