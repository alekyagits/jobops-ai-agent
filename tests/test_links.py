"""Jobs on no board whose own page says they are gone (JOB-166). Every site here is made up."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2 as httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from procrastinate.testing import InMemoryConnector
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

from jobops import links, manual, worker
from jobops.db.models import LinkCheck, Posting, PostingSource, Profile, Run, TailorRequest, User
from jobops.decisions import decide
from jobops.inbox import _reopen  # pyright: ignore[reportPrivateUsage]
from jobops.links import check_links, judge, say_closed, say_open
from jobops.manual import JobForm, add_job
from jobops.postings import NormalizedPosting
from jobops.postings.dedupe import store_postings
from jobops.profiles import sync_profiles
from jobops.retention import purge
from jobops.scoring.ranking import JobFilter, job_counts, ranked_jobs
from jobops.settings import get_settings
from jobops.web.jobs import jobs_router

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2027, 1, 2, 1, 0, tzinfo=UTC)
DAY = timedelta(days=1)
TEXT = "Linux " * 30
TITLE = "Junior DevOps Engineer"
URL = "https://jobs.example.com/job/junior-devops-engineer-3aagjixc"
LIST = "https://jobs.example.com/jobs/devops-jobs-in-hyderabad"
OPEN = f"<title>{TITLE}</title><h1>{TITLE}</h1><p>Apply now. Docker and Linux.</p>"


def answer(body: str, status: int = 200, final: str = URL, start: str = URL) -> httpx.Response:
    came_from = [httpx.Response(307, request=httpx.Request("GET", start))] if final != start else []
    request = httpx.Request("GET", final)
    return httpx.Response(status, html=body, request=request, history=came_from)


@pytest.mark.parametrize(
    "words",
    [
        "This role is no longer accepting applications.",
        "Sophos is no longer taking applications",
        "Sorry, this job was removed at 02:33 p.m.",
        "This opening has closed.",
        "This vacancy has now expired.",
        "This job posting has been filled",
        "Applications are closed for this job.",
        "This position is no longer available",
    ],
)
def test_a_page_that_says_the_job_is_closed(words: str) -> None:
    assert judge(TITLE, URL, answer(OPEN + words)).result == "closed"
    assert judge(TITLE, URL, answer(words, 410)).result == "closed"


@pytest.mark.parametrize(
    "words",
    [
        "We let you know when this position is filled.",
        "This position is open until filled.",
        "Report: the job is closed or the link is broken",
        "<p hidden>This job is no longer available</p>",
        "<div style='display:none'>This job has expired</div>",
        "<script>const text = 'This job has expired'</script>",
        "Our office is closed on Sundays.",
    ],
)
def test_words_that_do_not_close_an_open_job(words: str) -> None:
    assert judge(TITLE, URL, answer(OPEN + words)).result == "open"


@pytest.mark.parametrize(
    ("response", "result"),
    [
        (answer("DevOps jobs in Hyderabad", final=LIST), "gone"),
        # a list may name closed jobs, and this one too
        (answer(f"<h1>DevOps jobs</h1>{TITLE} This job is closed", final=LIST), "gone"),
        (answer("", 404), "gone"),
        (answer("gone", 410), "gone"),
        (answer("<h1>Page not found</h1>"), "gone"),
        (answer(OPEN, final=URL + "/?lang=en"), "open"),
        (answer(OPEN, final="https://www.jobs.example.com/en/new-address"), "open"),
        (answer("Welcome", final="https://jobs.example.com/login?next=1"), "unknown"),
        (answer("Our careers", final="https://other.example.org/"), "unknown"),
        (answer("<div id=app></div>"), "unknown"),
        (answer("This job is closed", 403), "unknown"),
        (answer("", 503), "unknown"),
    ],
)
def test_other_answers(response: httpx.Response, result: str) -> None:
    assert judge(TITLE, URL, response).result == result


# --- with a database --------------------------------------------------------------------


class Web:
    """Made-up sites. An address that is not set answers with an open job."""

    def __init__(self) -> None:
        self.pages: dict[str, httpx.Response | Exception] = {}
        self.robots = ""
        self.opened: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text=self.robots)
        url = str(request.url)
        self.opened.append(url)
        page = self.pages.get(url, httpx.Response(200, html=OPEN))
        if isinstance(page, Exception):
            raise page
        return httpx.Response(page.status_code, headers=page.headers, content=page.content)


CLOSED = httpx.Response(200, html=OPEN + "This job is closed.")
MOVED = httpx.Response(307, headers={"Location": LIST})


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch) -> Web:
    async def address(host: str, port: int) -> list[str]:
        return ["10.0.0.1" if host.startswith("private") else "93.184.216.34"]

    async def at_once(_self: object) -> None:
        return None

    monkeypatch.setattr(manual, "_addresses", address)
    monkeypatch.setattr("jobops.sources.http.RateLimiter.wait", at_once)
    web = Web()
    web.pages[LIST] = httpx.Response(200, html="<h1>DevOps jobs in Hyderabad</h1>")
    return web


@pytest.fixture
def db(engine: Engine) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            s.execute(delete(User).where(User.name != "owner"))
            for table in (Profile, Posting, Run):
                s.execute(delete(table))
            s.commit()

    wipe()
    sync_profiles(engine, [EXAMPLE])
    yield engine
    wipe()


type Check = Callable[..., dict[str, int]]


@pytest.fixture
def check(db: Engine, web: Web) -> Check:
    def go(now: datetime = NOW, **options: Any) -> dict[str, int]:
        return dict(check_links(db, transport=httpx.MockTransport(web), now=now, **options))

    return go


def add(db: Engine, url: str = URL, title: str = TITLE) -> int:
    with Session(db) as s:
        user = s.scalars(select(User.id).where(User.name == "owner")).one()
    form = JobForm(
        url=url,
        title=title,
        company="Example Corp",
        location="Hyderabad",
        description=TEXT,
    )
    return add_job(db, form, NOW, user)


def status(db: Engine, posting_id: int) -> str:
    with Session(db) as s:
        return s.get_one(Posting, posting_id).status


def listed(db: Engine) -> list[int]:
    with Session(db) as s:
        profile = s.scalars(select(Profile.id)).one()
    return [j.posting_id for j in ranked_jobs(db, profile, JobFilter(), NOW, 1, 50).jobs]


def test_a_closed_job_leaves_the_list_and_comes_back(db: Engine, web: Web, check: Check) -> None:
    job = add(db)
    assert check() == {"page open": 1}
    assert listed(db) == [job]
    web.pages[URL] = CLOSED
    assert check(NOW + DAY) == {"page closed": 1, "closed": 1}
    assert (status(db, job), listed(db)) == ("closed", [])
    web.pages[URL] = httpx.Response(403)
    assert check(NOW + 2 * DAY) == {"page unknown": 1}
    assert status(db, job) == "closed"
    del web.pages[URL]
    assert check(NOW + 3 * DAY) == {"page open": 1, "reopened": 1}
    assert listed(db) == [job]


def test_a_redirect_to_a_list_counts_the_second_time(db: Engine, web: Web, check: Check) -> None:
    """As on the site that started this: the link of a closed job led to all jobs of the city."""
    job = add(db)
    web.pages[URL] = MOVED
    assert check() == {"page gone": 1}
    assert check(NOW + timedelta(hours=1)) == {}  # too soon to ask again
    web.pages[URL] = httpx.ConnectError("no network")
    assert check(NOW + DAY) == {"page unknown": 1}
    assert status(db, job) == "new"
    web.pages[URL] = MOVED
    assert check(NOW + 2 * DAY) == {"page gone": 1, "closed": 1}
    assert status(db, job) == "closed"


def test_an_open_page_starts_the_count_again(db: Engine, web: Web, check: Check) -> None:
    job = add(db)
    for day, page in enumerate((MOVED, httpx.Response(200, html=OPEN), MOVED)):
        web.pages[URL] = page
        check(NOW + day * DAY)
    assert status(db, job) == "new"


def test_a_whole_site_that_looks_closed_is_asked_twice(db: Engine, web: Web, check: Check) -> None:
    for n in range(links.MANY_ON_A_SITE):
        add(db, url=f"{URL}-{n}", title=f"{TITLE} {n}")
        web.pages[f"{URL}-{n}"] = CLOSED
    assert check() == {"page gone": 5}
    assert check(NOW + DAY) == {"page gone": 5, "closed": 5}


def test_what_is_never_opened(db: Engine, web: Web, check: Check) -> None:
    for n, site in enumerate(("www.linkedin.com", "in.indeed.com", "private.example.com")):
        add(db, url=f"https://{site}/job/1", title=f"{TITLE} {n}")
    store_postings(  # a board lists it, so the board decides
        db,
        [
            NormalizedPosting(
                source="greenhouse",
                external_id="1",
                company="Example Corp",
                title="Platform Engineer",
                locations=("Hyderabad, India",),
                apply_url="https://boards.example.com/1",
                description_text="Linux",
                posted_at=NOW,
            )
        ],
    )
    assert check() == {"page unknown": 3}
    assert web.opened == []
    web.robots = "User-agent: *\nDisallow: /job/"
    add(db)
    assert check(NOW + DAY) == {"page unknown": 4}
    assert web.opened == []


def test_a_page_without_an_end_is_left(
    db: Engine, web: Web, check: Check, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(links, "MAX_PAGE_BYTES", 10)
    add(db)

    async def body() -> AsyncIterator[bytes]:
        yield b"x" * 100

    transport = httpx.MockTransport(
        lambda r: httpx.Response(200, content=body() if "/job/" in r.url.path else b"")
    )
    assert dict(check_links(db, transport=transport, now=NOW)) == {"page unknown": 1}


def test_a_dry_run_and_the_switch(
    db: Engine, web: Web, check: Check, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = add(db)
    web.pages[URL] = CLOSED
    assert check(dry_run=True) == {"page closed": 1}
    monkeypatch.setenv("JOBOPS_LINK_CHECK", "false")
    get_settings.cache_clear()
    assert check() == {}
    monkeypatch.undo()
    get_settings.cache_clear()
    assert status(db, job) == "new"


def test_the_inbox_does_not_open_it_again(db: Engine, web: Web, check: Check) -> None:
    """Its reports can be older than the page."""
    job = add(db)
    web.pages[URL] = CLOSED
    check()
    with Session(db) as s:
        _reopen(s, job)
        s.commit()
    assert status(db, job) == "closed"


def test_a_job_the_inbox_closed_is_not_opened_by_its_page(
    db: Engine, web: Web, check: Check
) -> None:
    job = add(db)
    web.pages[URL] = CLOSED
    check()
    with Session(db) as s:
        for listing in s.scalars(select(PostingSource).where(PostingSource.posting_id == job)):
            listing.missed_runs = 2
        s.commit()
    del web.pages[URL]
    assert check(NOW + DAY) == {}


def test_what_a_person_says_counts_more(db: Engine, web: Web, check: Check) -> None:
    job = add(db)
    assert say_closed(db, job, NOW)
    assert not say_closed(db, job, NOW)
    assert check() == {}
    assert say_open(db, job)  # a slip: the page is asked again
    assert not say_open(db, job)
    web.pages[URL] = CLOSED
    assert check() == {"page closed": 1, "closed": 1}
    assert say_open(db, job)  # the page is wrong
    assert check(NOW + DAY) == {}
    assert listed(db) == [job]


def test_an_application_stays_and_the_check_goes_with_the_job(
    db: Engine, web: Web, check: Check
) -> None:
    applied, other = add(db), add(db, url=URL + "-2", title="Platform Engineer")
    with Session(db) as s:
        profile = s.scalars(select(Profile.id)).one()
    decide(db, profile, applied, "applied", NOW)
    web.pages[URL] = web.pages[URL + "-2"] = CLOSED
    assert check()["closed"] == 2
    shown = ranked_jobs(db, profile, JobFilter(show="applied"), NOW, 1, 50).jobs
    assert [(j.posting_id, j.closed) for j in shown] == [(applied, True)]
    purge(db, now=NOW + 30 * DAY)
    with Session(db) as s:
        assert list(s.scalars(select(LinkCheck.posting_id))) == [applied]
        assert s.get(Posting, other) is None


# --- the buttons ------------------------------------------------------------------------


@pytest.fixture
def client(db: Engine) -> TestClient:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    headers = {"Sec-Fetch-Site": "same-origin"}
    return TestClient(app, base_url="http://127.0.0.1", headers=headers, follow_redirects=False)


def test_the_buttons(db: Engine, client: TestClient) -> None:
    job = add(db)
    assert "Job closed?" in client.get("/").text
    assert f"/jobs/{job}/closed" in client.get(f"/jobs/{job}").text
    hx = {"HX-Request": "true"}
    row = client.post(f"/jobs/{job}/closed?view=row", headers=hx).text
    assert "Marked as closed" in row
    assert f"/jobs/{job}/reopen" in row
    assert listed(db) == []
    page = client.get(f"/jobs/{job}")
    assert page.status_code == 404
    assert "put it back" in page.text
    assert TITLE not in page.text
    assert "Undone" in client.post(f"/jobs/{job}/reopen?view=row&back=1", headers=hx).text
    assert listed(db) == [job]


def test_a_closed_job_is_nowhere_unless_applied_to(db: Engine, client: TestClient) -> None:
    job = add(db)
    with Session(db) as s:
        profile = s.scalars(select(Profile.id)).one()
        s.add(
            TailorRequest(
                profile_id=profile, posting_id=job, role="sre", state="waiting", requested_at=NOW
            )
        )
        s.commit()
    places = ["/", "/?show=found", "/?show=saved", "/?days=1", "/tracker", "/resumes"]
    decide(db, profile, job, "save", NOW)
    assert TITLE in client.get("/?show=saved").text
    assert TITLE in client.get("/tracker").text
    assert TITLE in client.get("/resumes").text
    assert say_closed(db, job, NOW)
    places += [f"/?job={job}", f"/jobs/{job}", f"/jobs/{job}/drawer"]
    assert [p for p in places if TITLE in client.get(p).text] == []
    assert job_counts(db, profile, NOW).saved == 0
    decide(db, profile, job, "undo", NOW)
    decide(db, profile, job, "skip", NOW)
    assert TITLE not in client.get("/?show=skipped").text
    decide(db, profile, job, "undo", NOW)
    decide(db, profile, job, "applied", NOW)
    for place in ("/?show=applied", "/tracker", "/resumes", f"/jobs/{job}"):
        assert TITLE in client.get(place).text
    assert TITLE not in client.get("/").text


def test_a_job_on_a_board_has_no_such_button(db: Engine, client: TestClient) -> None:
    job = add(db)
    with Session(db) as s:
        s.add(PostingSource(posting_id=job, source="lever", external_id="1", url=URL))
        s.commit()
    assert "Job closed" not in client.get("/").text
    assert client.post(f"/jobs/{job}/closed").status_code == 303
    assert listed(db) == [job]


# --- the worker -------------------------------------------------------------------------


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.mark.anyio
async def test_the_worker_looks_before_the_morning_run(monkeypatch: pytest.MonkeyPatch) -> None:
    with worker.app.replace_connector(InMemoryConnector()):
        assert [await worker.maybe_check_links() for _ in range(2)] == [True, False]
    registry: Any = worker.app.periodic_registry
    assert "30 6 * * *" in {task.cron for task in registry.periodic_tasks.values()}
    monkeypatch.setenv("JOBOPS_LINK_CHECK", "false")
    get_settings.cache_clear()
    with worker.app.replace_connector(InMemoryConnector()):
        assert not await worker.maybe_check_links()
    monkeypatch.undo()
    get_settings.cache_clear()
