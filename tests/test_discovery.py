"""Adzuna discovery: new employers are recorded, boards detected, nothing auto-added."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2 as httpx
import pytest
from sqlalchemy import Engine, delete, select, update
from sqlalchemy.orm import Session

from jobops.db.models import Company, DiscoveredCompany, Posting, RawFetch, Run
from jobops.discovery import (
    RECHECK_AFTER,
    collect,
    detect,
    due,
    proposals,
    reject,
    render,
    scan,
    slug_candidates,
    watchlist_line,
)
from jobops.postings import from_source
from jobops.postings.dedupe import store_postings
from jobops.sources import PoliteClient, SourcePosting

pytestmark = pytest.mark.anyio

LEVER_SAMPLE = (Path(__file__).parent / "fixtures" / "lever" / "postings.json").read_text(
    encoding="utf-8"
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_slug_candidates() -> None:
    assert slug_candidates("Example Corp Pvt. Ltd.") == [
        "example",
        "examplecorp",
        "example-corp",
        "examplecorppvtltd",
    ]
    assert slug_candidates("Acme") == ["acme"]
    assert slug_candidates("Acme Technologies") == [
        "acme",
        "acmetechnologies",
        "acme-technologies",
    ]
    assert slug_candidates("Big Data Co") == ["bigdata", "big-data", "bigdataco"]
    assert slug_candidates("???") == []


# --- probing boards over a fake network -------------------------------------------------


def boards(lever_slugs: set[str], down: bool = False, seen: list[str] | None = None) -> object:
    """Greenhouse and Ashby know nobody; Lever lists the sample for ``lever_slugs``."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if seen is not None:
            seen.append(f"{request.url.host}{request.url.path}")
        if down:
            return httpx.Response(503)
        if request.url.host == "api.lever.co" and request.url.path.rsplit("/", 1)[1] in (
            lever_slugs
        ):
            return httpx.Response(
                200, text=LEVER_SAMPLE, headers={"Content-Type": "application/json"}
            )
        return httpx.Response(404, json={"ok": False})

    return handle


def client(handler: object) -> PoliteClient:
    return PoliteClient(
        user_agent="jobops-test",
        max_attempts=1,
        rate_overrides={"greenhouse": 1000, "lever": 1000, "ashby": 1000},
        transport=httpx.MockTransport(handler),  # pyright: ignore[reportArgumentType]
    )


async def test_board_listing_an_adzuna_title_is_proposed() -> None:
    seen: list[str] = []
    async with client(boards({"examplecorp"}, seen=seen)) as c:
        found = await detect(c, "Example Corp", ["Sr. DevOps Engineer", "DevOps Engineer"])

    assert (found.status, found.ats, found.board_slug) == ("proposed", "lever", "examplecorp")
    assert (found.board_jobs, found.matched_titles) == (2, 1)
    assert found.tried == (
        "greenhouse:example",
        "greenhouse:examplecorp",
        "greenhouse:example-corp",
        "lever:example",
        "lever:examplecorp",
    )
    assert seen[-1] == "api.lever.co/v0/postings/examplecorp"  # stopped at the first match


async def test_board_without_matching_titles_is_unconfirmed() -> None:
    async with client(boards({"example"})) as c:
        found = await detect(c, "Example Corp", ["Payroll Specialist"])
    assert (found.status, found.ats, found.board_slug) == ("unconfirmed", "lever", "example")
    assert found.matched_titles == 0
    assert found.tried[-1] == "ashby:example-corp"  # kept looking for a better board


async def test_no_board_is_not_found() -> None:
    async with client(boards(set())) as c:
        found = await detect(c, "Example Corp", ["DevOps Engineer"])
    assert found.status == "not_found"
    assert len(found.tried) == 3 * 3  # three slugs on each of three ATS
    assert found.ats is None


async def test_a_failing_board_leaves_it_pending() -> None:
    async with client(boards(set(), down=True)) as c:
        found = await detect(c, "Example Corp", ["DevOps Engineer"])
    assert found.status == "pending"
    assert found.tried == ("greenhouse:example",)


# --- the database flow ------------------------------------------------------------------


@pytest.fixture
def clean(engine: Engine) -> Engine:
    with Session(engine) as s:
        for table in (DiscoveredCompany, Posting, RawFetch, Run, Company):
            s.execute(delete(table))
        s.commit()
    return engine


def listing(source: str, external_id: str, company: str, title: str) -> SourcePosting:
    return SourcePosting(
        source=source,
        external_id=external_id,
        title=title,
        company=company,
        url=f"https://example.com/{external_id}",
        locations=("Hyderabad, Telangana",),
    )


def seed(engine: Engine) -> None:
    with Session(engine) as s:
        s.add(Company(name="Watched Co", ats="lever", board_slug="watched"))
        s.add(Company(name="Paused Co", ats="lever", board_slug="paused", watchlist=False))
        s.commit()
    store_postings(
        engine,
        [
            from_source(p)
            for p in (
                listing("adzuna", "a1", "Example Corp Pvt Ltd", "DevOps Engineer"),
                listing("adzuna", "a2", "Example Corp", "Data Engineer"),
                listing("adzuna", "a3", "Other Labs", "SRE"),
                listing("adzuna", "a4", "Watched Co", "SRE"),
                listing("adzuna", "a5", "Paused Co", "SRE"),
                listing("adzuna", "a6", "Gone Co", "SRE"),
                listing("lever", "l1", "Board Only Co", "SRE"),
            )
        ],
    )
    with Session(engine) as s:
        s.execute(update(Posting).where(Posting.company_name == "Gone Co").values(status="closed"))
        s.commit()


def rows(engine: Engine) -> dict[str, DiscoveredCompany]:
    with Session(engine) as s:
        return {r.name_key: r for r in s.scalars(select(DiscoveredCompany))}


def test_collect_records_only_unknown_employers_of_open_adzuna_postings(clean: Engine) -> None:
    seed(clean)
    report = collect(clean)

    got = rows(clean)
    assert set(got) == {"example", "other"}
    example = got["example"]
    assert example.status == "pending"
    assert example.adzuna_postings == 2
    assert sorted(example.titles) == ["Data Engineer", "DevOps Engineer"]
    assert (report.seen, report.new, report.added) == (2, 2, 0)

    again = collect(clean)
    assert (again.seen, again.new) == (2, 0)
    assert len(rows(clean)) == 2


def test_proposal_is_marked_added_once_in_the_watchlist(clean: Engine) -> None:
    seed(clean)
    collect(clean)
    with Session(clean) as s:
        s.add(Company(name="Example Corp", ats="lever", board_slug="examplecorp"))
        s.commit()

    report = collect(clean)
    assert report.added == 1
    assert rows(clean)["example"].status == "added"


def test_due_takes_pending_first_by_postings_and_rechecks_old_misses(clean: Engine) -> None:
    seed(clean)
    collect(clean)
    now = datetime.now(UTC)
    assert [r.name_key for r in due(clean, 10, now)] == ["example", "other"]
    assert [r.name_key for r in due(clean, 1, now)] == ["example"]

    with Session(clean) as s:
        s.execute(
            update(DiscoveredCompany).values(status="not_found", checked_at=now - timedelta(days=1))
        )
        s.commit()
    assert due(clean, 10, now) == []
    assert len(due(clean, 10, now + RECHECK_AFTER)) == 2


async def test_scan_proposes_but_never_adds_to_the_watchlist(clean: Engine) -> None:
    seed(clean)
    report = await scan(clean, limit=10, client=client(boards({"examplecorp"})))

    assert report.checked == 2
    assert report.found == {"proposed": 1, "not_found": 1}
    got = rows(clean)
    assert (got["example"].status, got["example"].board_slug) == ("proposed", "examplecorp")
    assert got["example"].checked_at is not None
    assert got["other"].status == "not_found"

    with Session(clean) as s:
        assert sorted(s.scalars(select(Company.name))) == ["Paused Co", "Watched Co"]

    listed = proposals(clean)
    assert [r.name_key for r in listed] == ["example"]
    assert watchlist_line(listed[0]) == "  - {name: Example Corp, board_slug: examplecorp}"
    text = render(listed)
    assert "https://jobs.lever.co/examplecorp" in text
    assert "add under 'lever:'" in text
    assert "Other Labs" in render(proposals(clean, every=True), every=True)


def test_reject_hides_a_proposal(clean: Engine) -> None:
    seed(clean)
    collect(clean)
    with Session(clean) as s:
        s.execute(
            update(DiscoveredCompany)
            .where(DiscoveredCompany.name_key == "example")
            .values(status="proposed", ats="lever", board_slug="examplecorp")
        )
        s.commit()

    assert reject(clean, "Example Corp Private Limited")  # same employer, other spelling
    assert proposals(clean) == []
    assert not reject(clean, "Nobody Inc")
    assert render([]).startswith("no proposals yet")
