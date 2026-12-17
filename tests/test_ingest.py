"""Raw responses are stored before parsing, for every fetch, and survive parser crashes."""

from __future__ import annotations

import hashlib

import httpx2 as httpx
import pytest
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from jobops.db.models import Company, Run
from jobops.ingest import RawFetchRecorder, finish_run, raw_fetches_for, start_run
from jobops.sources import (
    CompanyTarget,
    PoliteClient,
    SourceAdapter,
    SourcePosting,
    collect_all,
)

pytestmark = pytest.mark.anyio

BODY = '{"jobs": [{"id": 7, "title": "Platform Engineer"}]}'


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class JsonSource(SourceAdapter):
    """Parses fine.

    Endpoints:
        GET https://ok.example.com/{slug}/jobs
    """

    name = "ok"

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        resp = await client.get(self.name, f"https://ok.example.com/{company.board_slug}/jobs")
        return [
            SourcePosting(self.name, str(j["id"]), j["title"], company.name, str(resp.url))
            for j in resp.json()["jobs"]
        ]


class BrokenParser(SourceAdapter):
    """Fetches fine, then the parser crashes.

    Endpoints:
        GET https://ok.example.com/{slug}/jobs
    """

    name = "broken"

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        resp = await client.get(self.name, f"https://ok.example.com/{company.board_slug}/jobs")
        return [resp.json()["no_such_key"]]


class DownSource(SourceAdapter):
    """Server error on every try.

    Endpoints:
        GET https://down.example.com/jobs
    """

    name = "down"

    async def fetch(self, client: PoliteClient, company: CompanyTarget) -> list[SourcePosting]:
        await client.get(self.name, "https://down.example.com/jobs")
        return []


def handler(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/robots.txt":
        return httpx.Response(404)
    if request.url.host == "down.example.com":
        return httpx.Response(503, text="maintenance")
    if request.url.path.startswith("/gone"):
        return httpx.Response(404, text="no such board")
    return httpx.Response(200, text=BODY, headers={"Content-Type": "application/json"})


def add_company(engine: Engine, name: str, slug: str) -> CompanyTarget:
    with Session(engine) as s:
        c = Company(name=name, ats="greenhouse", board_slug=slug)
        s.add(c)
        s.commit()
        return CompanyTarget(name=name, board_slug=slug, company_id=c.id)


async def run_once(engine: Engine, work: list[tuple[SourceAdapter, list[CompanyTarget]]]) -> int:
    run_id = start_run(engine, trigger="manual")
    async with PoliteClient(
        user_agent="jobops-test",
        max_attempts=2,
        rate_overrides={"ok": 1000, "broken": 1000, "down": 1000},
        transport=httpx.MockTransport(handler),
        backoff=lambda _s: 0,
        on_response=RawFetchRecorder(engine, run_id),
    ) as client:
        report = await collect_all(client, work)
    finish_run(engine, run_id, report)
    return run_id


async def test_every_fetch_is_stored_with_its_details(engine: Engine) -> None:
    acme = add_company(engine, "Acme", "acme")
    gone = add_company(engine, "Gone Co", "gone")
    run_id = await run_once(engine, [(JsonSource(), [acme, gone]), (DownSource(), [acme])])

    rows = raw_fetches_for(engine, run_id)
    by_url = {(r.source, r.url): r for r in rows}
    assert len(rows) == 3  # two companies for "ok", one final 503 for "down"

    ok = by_url[("ok", "https://ok.example.com/acme/jobs")]
    assert (ok.status_code, ok.body, ok.company_id) == (200, BODY, acme.company_id)
    assert ok.content_type == "application/json"
    assert ok.body_sha256 == hashlib.sha256(BODY.encode()).hexdigest()

    missing = by_url[("ok", "https://ok.example.com/gone/jobs")]
    assert (missing.status_code, missing.body, missing.company_id) == (
        404,
        "no such board",
        gone.company_id,
    )

    down = by_url[("down", "https://down.example.com/jobs")]
    assert (down.status_code, down.body) == (503, "maintenance")

    with Session(engine) as s:
        run = s.get_one(Run, run_id)
        assert run.status == "partial"
        assert run.finished_at is not None
        assert run.counts["ok"] == {
            "fetched": 1,
            "outside": 0,
            "new": 0,
            "closed": 0,
            "errors": 1,
            "changed": 0,
            "calls": 2,
        }
        assert run.counts["down"] == {
            "fetched": 0,
            "outside": 0,
            "new": 0,
            "closed": 0,
            "errors": 1,
            "changed": 0,
            "calls": 2,  # the 503 was retried once
        }


async def test_parser_crash_keeps_raw_payload(engine: Engine) -> None:
    beta = add_company(engine, "Beta", "beta")
    run_id = await run_once(engine, [(BrokenParser(), [beta])])

    rows = raw_fetches_for(engine, run_id, source="broken")
    assert [(r.status_code, r.body, r.company_id) for r in rows] == [(200, BODY, beta.company_id)]
    with Session(engine) as s:
        assert s.get_one(Run, run_id).status == "failed"


async def test_rows_are_scoped_to_their_run(engine: Engine) -> None:
    gamma = add_company(engine, "Gamma", "gamma")
    first = await run_once(engine, [(JsonSource(), [gamma])])
    second = await run_once(engine, [(JsonSource(), [gamma])])
    assert len(raw_fetches_for(engine, first)) == 1
    assert len(raw_fetches_for(engine, second)) == 1
    assert raw_fetches_for(engine, first, source="other") == []
