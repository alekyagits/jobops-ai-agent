"""Jobs added by hand (JOB-48): the form, reading a link, and what happens afterwards."""

from __future__ import annotations

import asyncio
import html
import json
from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx2 as httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, delete, select
from sqlalchemy.orm import Session

import jobops.manual
from jobops.db.models import Application, EvalLabel, Posting, PostingSource, Prescore, Profile, Run
from jobops.manual import JobForm, LinkError, add_job, paste_only, read_link
from jobops.postings import NormalizedPosting
from jobops.postings.area import purge_outside
from jobops.postings.dedupe import store_postings
from jobops.postings.lifecycle import close_missing
from jobops.profiles import sync_profiles
from jobops.scoring.agent import ScoreJob
from jobops.web.jobs import jobs_router

EXAMPLE = Path(__file__).parents[1] / "profiles" / "example.yaml"
NOW = datetime(2026, 12, 15, 9, 0, tzinfo=UTC)
OWN = {"Sec-Fetch-Site": "same-origin"}
TEXT = (
    "We run <b>Kubernetes</b> & Terraform on AWS.\r\n\r\n- 2-4 years of experience\r\n"
    "- Python scripting and CI/CD pipelines for many teams across the company"
)
VALUES = {
    "title": "Site Reliability Engineer",
    "company": "Example Corp",
    "location": "Bangalore",
    "work_mode": "hybrid",
    "posted": "2026-12-10",
    "url": "https://jobs.example.com/1",
    "description": TEXT,
}


@pytest.fixture
def db(engine: Engine) -> Iterator[Engine]:
    def wipe() -> None:
        with Session(engine) as s:
            for table in (Application, EvalLabel, Posting, Run, Profile):
                s.execute(delete(table))
            s.commit()

    wipe()
    sync_profiles(engine, [EXAMPLE])
    yield engine
    wipe()


@pytest.fixture
def client(db: Engine) -> TestClient:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: NOW))
    return TestClient(app, base_url="http://127.0.0.1", headers=OWN, follow_redirects=False)


def form(**changes: str) -> JobForm:
    return JobForm.from_values({**VALUES, **changes})


def stored(engine: Engine) -> Posting:
    with Session(engine) as s:
        return s.scalars(select(Posting)).one()


def finish_run(engine: Engine, checked: dict[str, set[str]]) -> None:
    with Session(engine) as s:
        run = Run(trigger="manual")
        s.add(run)
        s.commit()
        run_id = run.id
    close_missing(engine, run_id, checked)


# --- adding ----------------------------------------------------------------------------


def test_an_added_job_is_normalized_scored_and_offered(db: Engine, client: TestClient) -> None:
    response = client.post("/add", data=VALUES)
    posting = stored(db)
    assert response.status_code == 303
    assert response.headers["location"] == f"/jobs/{posting.id}"
    assert posting.locations == ["Bengaluru, India"]
    assert posting.work_mode == "hybrid"
    assert (posting.experience_min, posting.experience_max) == (2, 4)
    assert "Kubernetes" in posting.skills
    assert posting.posted_at == datetime(2026, 12, 10, tzinfo=UTC)
    # Pasted text is text: markup in it is shown, never used.
    assert (posting.description_text or "").startswith("We run <b>Kubernetes</b> & Terraform")
    with Session(db) as s:
        assert s.scalars(select(PostingSource.source)).all() == ["manual"]
        assert s.scalars(select(Prescore.posting_id)).all() == [posting.id]
    assert ScoreJob(db, "example", clock=lambda: NOW).pending(10) == [str(posting.id)]


def test_it_is_marked_in_the_list_and_on_its_card(client: TestClient) -> None:
    card = client.get(client.post("/add", data=VALUES).headers["location"]).text
    assert "Added by you" in card
    assert 'href="https://jobs.example.com/1"' in card
    assert "Added by you" in client.get("/").text


def test_a_job_without_a_link_location_or_date(db: Engine, client: TestClient) -> None:
    blank = {**VALUES, "url": "", "location": "", "posted": "", "work_mode": ""}
    card = client.get(client.post("/add", data=blank).headers["location"])
    assert card.status_code == 200
    assert "Open the original posting" not in card.text
    assert stored(db).posted_at is None


def test_adding_it_twice_keeps_one_job(db: Engine) -> None:
    assert add_job(db, form(), NOW, 1) == add_job(db, form(), NOW, 1)
    with Session(db) as s:
        assert len(s.scalars(select(PostingSource.id)).all()) == 1
    assert stored(db).status == "new"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("title", "  "),
        ("company", ""),
        ("description", "Too short"),
        ("description", "x" * 100_001),
        ("url", "javascript:alert(1)"),
        ("url", "https://[bad"),
        ("work_mode", "sometimes"),
        ("posted", "2026-12-16"),
        ("posted", "yesterday"),
    ],
)
def test_problems(field: str, value: str) -> None:
    assert list(form(**{field: value}).problems(date(2026, 12, 15))) == [field]


def test_a_refused_form_keeps_what_was_typed(db: Engine, client: TestClient) -> None:
    response = client.post("/add", data={**VALUES, "title": "", "company": '"><script>x'})
    assert response.status_code == 422
    assert "Enter the job title." in response.text
    assert "<script>x" not in response.text
    assert "Python scripting" in response.text
    with Session(db) as s:
        assert s.scalars(select(Posting.id)).all() == []


def test_only_own_pages_and_local_hosts(client: TestClient) -> None:
    other = {"Sec-Fetch-Site": "cross-site"}
    assert client.post("/add", data=VALUES, headers=other).status_code == 403
    assert client.post("/add/read", data=VALUES, headers=other).status_code == 403
    assert client.get("/add", headers={"Host": "evil.example.com"}).status_code == 421


def test_the_empty_form(client: TestClient) -> None:
    response = client.get("/add")
    assert response.status_code == 200
    assert 'placeholder="Hyderabad; Bengaluru"' in response.text


def test_today_is_the_date_in_india(db: Engine) -> None:
    app = FastAPI()
    app.include_router(jobs_router(db, clock=lambda: datetime(2026, 12, 15, 20, 0, tzinfo=UTC)))
    client = TestClient(app, base_url="http://127.0.0.1", headers=OWN, follow_redirects=False)
    assert 'max="2026-12-16"' in client.get("/add").text
    assert client.post("/add", data={**VALUES, "posted": "2026-12-16"}).status_code == 303


def test_a_huge_form_is_refused(client: TestClient) -> None:
    assert client.post("/add", data={"description": "x" * 1_000_001}).status_code == 413


# --- afterwards ------------------------------------------------------------------------


def test_runs_do_not_close_it(db: Engine) -> None:
    add_job(db, form(), NOW, 1)
    for _ in range(3):
        finish_run(db, {"greenhouse": {"Example Corp"}})
    assert stored(db).status == "new"


def test_a_board_that_lists_it_too_decides(db: Engine) -> None:
    add_job(db, form(), NOW, 1)
    board = NormalizedPosting(
        source="greenhouse",
        external_id="1",
        company="Example Corp",
        title=VALUES["title"],
        locations=("Bengaluru, India",),
        apply_url="https://boards.example.com/1",
    )
    store_postings(db, [board])
    for _ in range(2):
        finish_run(db, {"greenhouse": {"Example Corp"}})
    assert stored(db).status == "closed"


def test_the_area_purge_leaves_it(db: Engine) -> None:
    add_job(db, form(location="Pune"), NOW, 1)
    assert purge_outside(db, frozenset({"Hyderabad, India"})).postings == 0
    assert stored(db).locations == ["Pune, India"]


# --- reading a link --------------------------------------------------------------------

Handler = Callable[[httpx.Request], httpx.Response]
URL = "https://careers.example.com/jobs/1"
JOB: dict[str, object] = {
    "@context": "https://schema.org",
    "@type": "JobPosting",
    "title": "SRE &amp; Platform",
    "hiringOrganization": {"@type": "Organization", "name": "Example Corp"},
    "datePosted": "2026-12-01T10:00:00Z",
    "jobLocation": [
        {"address": {"addressLocality": "Hyderabad", "addressRegion": "TS", "addressCountry": "IN"}}
    ],
    "description": html.escape("<p>Run Kubernetes.</p><ul><li>Python</li></ul>"),
}


def page(data: object) -> str:
    return f'<html><script type="application/ld+json">{json.dumps(data)}</script></html>'


@pytest.fixture
def addresses(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Host name -> address; every other host is public."""
    private: dict[str, str] = {}

    async def look_up(host: str, port: int) -> list[str]:
        return [private.get(host, "93.184.216.34")]

    monkeypatch.setattr(jobops.manual, "_addresses", look_up)
    return private


def read(handler: Handler, url: str = URL) -> JobForm:
    return asyncio.run(read_link(url, httpx.MockTransport(handler)))


def serve(body: str, robots: str = "") -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=robots if request.url.path == "/robots.txt" else body)

    return handler


def missing(request: httpx.Request) -> httpx.Response:
    return httpx.Response(404)


@pytest.mark.parametrize("data", [JOB, [JOB], {"@graph": [{"@type": "Organization"}, JOB]}])
def test_reads_the_job_from_a_page(addresses: dict[str, str], data: object) -> None:
    assert read(serve(page(data))) == JobForm(
        url=URL,
        title="SRE & Platform",
        company="Example Corp",
        location="Hyderabad, TS, India",
        posted="2026-12-01",
        description="Run Kubernetes.\n- Python",
    )


def test_reads_a_remote_job(addresses: dict[str, str]) -> None:
    remote = {
        **JOB,
        "jobLocationType": "TELECOMMUTE",
        "applicantLocationRequirements": {"@type": "Country", "name": "India"},
    }
    found = read(serve(page(remote)))
    assert (found.work_mode, found.location) == ("remote", "Remote, India")


@pytest.mark.parametrize(
    ("handler", "message"),
    [
        (serve("<html>No data</html>"), "no job details"),
        (serve('<script type="application/ld+json">{broken</script>'), "no job details"),
        (serve(page(JOB), robots="User-agent: *\nDisallow: /jobs"), "does not allow"),
        (missing, "HTTP 404"),
    ],
)
def test_links_that_cannot_be_read(
    addresses: dict[str, str], handler: Handler, message: str
) -> None:
    with pytest.raises(LinkError, match=message):
        read(handler)


@pytest.mark.parametrize("url", ["", "ftp://example.com/1", "file:///etc/passwd", "https://"])
def test_only_web_links(url: str) -> None:
    with pytest.raises(LinkError, match="Enter a link"):
        read(serve(page(JOB)), url)


@pytest.mark.parametrize(
    "host", ["www.linkedin.com", "in.indeed.com", "naukri.com", "www.foundit.in", "instahyre.com"]
)
def test_job_boards_are_never_opened(addresses: dict[str, str], host: str) -> None:
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return httpx.Response(200, text=page(JOB))

    assert paste_only(host)
    with pytest.raises(LinkError, match="does not open this job board"):
        read(handler, f"https://{host}/jobs/1")
    assert asked == []


@pytest.mark.parametrize("address", ["127.0.0.1", "192.168.1.10", "169.254.169.254", "::1"])
def test_private_addresses_are_refused(addresses: dict[str, str], address: str) -> None:
    addresses["careers.example.com"] = address
    with pytest.raises(LinkError, match="public website"):
        read(serve(page(JOB)))


@pytest.mark.parametrize(
    ("target", "message"),
    [
        ("http://router.example.com/jobs/1", "public website"),
        ("https://www.linkedin.com/jobs/1", "does not open this job board"),
        ("https://closed.example.com/jobs/1", "does not allow"),
    ],
)
def test_redirects_follow_the_same_rules(
    addresses: dict[str, str], target: str, message: str
) -> None:
    addresses["router.example.com"] = "192.168.1.1"
    opened: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            closed = request.url.host == "closed.example.com"
            return httpx.Response(200, text="User-agent: *\nDisallow: /" if closed else "")
        opened.append(request.url.host)
        return httpx.Response(302, headers={"Location": target})

    with pytest.raises(LinkError, match=message):
        read(handler)
    assert opened == ["careers.example.com"]


def test_the_form_is_filled_in_but_nothing_is_stored(
    db: Engine, client: TestClient, monkeypatch: pytest.MonkeyPatch, addresses: dict[str, str]
) -> None:
    monkeypatch.setattr(httpx, "AsyncHTTPTransport", lambda: httpx.MockTransport(serve(page(JOB))))
    response = client.post("/add/read", data={"url": URL})
    assert response.status_code == 200
    assert "Check the details below" in response.text
    assert 'value="Example Corp"' in response.text
    with Session(db) as s:
        assert s.scalars(select(Posting.id)).all() == []


def test_a_link_that_fails_keeps_what_was_typed(client: TestClient) -> None:
    typed = {**VALUES, "url": "https://www.linkedin.com/jobs/view/1"}
    response = client.post("/add/read", data=typed)
    assert response.status_code == 422
    assert "does not open this job board" in response.text
    assert 'value="Site Reliability Engineer"' in response.text


def test_an_old_job_by_hand_follows_the_age_rule(client: TestClient) -> None:
    old = (NOW - timedelta(days=90)).date().isoformat()
    card = client.post("/add", data={**VALUES, "posted": old}).headers["location"]
    assert client.get(card).status_code == 200
    assert "Added by you" not in client.get("/").text
