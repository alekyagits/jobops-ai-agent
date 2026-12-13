"""Adzuna discovery: find the ATS of new employers and propose them for review (JOB-28).

Adzuna lists jobs from employers the watchlist does not know. For each such employer:

1. ``collect`` records it in ``discovered_company`` with its open Adzuna postings and
   up to 20 titles. Employers already in ``company`` (watchlisted or switched off) are
   skipped, and a proposal whose company was since added is marked ``added``.
2. ``detect`` looks for its public board on the ATS we have adapters for. Adzuna gives
   no careers-page URL (its links go through adzuna.in), so we guess board slugs from
   the name ("Example Corp Pvt Ltd" -> ``examplecorp``, ``example-corp``, ...) and ask
   each ATS's public API, politely and with robots.txt respected. A board that lists at
   least one of the employer's Adzuna titles is ``proposed``; a board that answers but
   lists none of them is ``unconfirmed`` (the slug may belong to another company).
3. ``python -m jobops.discovery list`` shows the proposals with the watchlist lines to
   paste. **Nothing is ever added to the watchlist automatically**: you review, edit
   ``watchlist.yaml`` and run ``make watchlist``; ``reject`` hides a proposal for good.

    python -m jobops.discovery scan [--limit 20]   # collect, then probe up to N employers
    python -m jobops.discovery list [--all]        # proposals (and every status with --all)
    python -m jobops.discovery reject "Example Corp"
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from opentelemetry import trace
from sqlalchemy import Engine, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import Company, DiscoveredCompany, Posting, PostingSource
from jobops.postings.dedupe import LEGAL_SUFFIX, normalize_company, normalize_title
from jobops.sources import ADAPTERS, CompanyTarget, FetchError, PoliteClient
from jobops.watchlist import PUBLIC_BOARD_URL

log = logging.getLogger(__name__)
tracer = trace.get_tracer(__name__)

#: The ATS we can ingest, in the order they are probed.
PROBE_ATS = ("greenhouse", "lever", "ashby")
#: Slug guesses per employer; with three ATS that is at most 12 requests.
MAX_SLUGS = 4
#: Titles kept per employer for matching against its board.
MAX_TITLES = 20
#: Employers probed per scan, and how long before a "not found" is tried again.
DEFAULT_LIMIT = 20
RECHECK_AFTER = timedelta(days=30)
#: Legal forms only; unlike ``LEGAL_SUFFIX`` it keeps words such as "Labs" or "Corp",
#: which are often part of a board slug.
LEGAL_FORMS = re.compile(
    r"\b(?:pvt|private|ltd|limited|inc|incorporated|llc|llp|plc|gmbh|co)\b\.?", re.I
)


def slug_candidates(name: str) -> list[str]:
    """Board slugs worth trying for an employer name.

    "Example Corp Pvt. Ltd." -> ["example", "examplecorp", "example-corp",
    "examplecorppvtltd"]: the core name, the name without legal forms (plain and
    hyphenated), then every word, as some boards use the full registered name.
    """
    lower = name.lower()
    core = re.findall(r"[a-z0-9]+", LEGAL_SUFFIX.sub(" ", lower))
    named = re.findall(r"[a-z0-9]+", LEGAL_FORMS.sub(" ", lower))
    every = re.findall(r"[a-z0-9]+", lower)
    out: list[str] = []
    for slug in ("".join(core), "".join(named), "-".join(named), "".join(every)):
        if slug and slug not in out:
            out.append(slug)
    return out[:MAX_SLUGS]


@dataclass
class ScanReport:
    seen: int = 0  # employers on Adzuna that are not in the watchlist
    new: int = 0
    added: int = 0  # proposals whose company is in the watchlist now
    checked: int = 0
    found: dict[str, int] = field(default_factory=dict[str, int])  # status -> count


def collect(engine: Engine, now: datetime | None = None) -> ScanReport:
    """Record employers of open Adzuna postings that the watchlist does not know."""
    now = now or datetime.now(UTC)
    report = ScanReport()
    with Session(engine) as s:
        rows = s.execute(
            select(Posting.company_name, Posting.title)
            .join(PostingSource, PostingSource.posting_id == Posting.id)
            .where(PostingSource.source == "adzuna", Posting.status != "closed")
            .distinct()
        ).all()
        known = {normalize_company(n) for n in s.scalars(select(Company.name))}

        names: dict[str, str] = {}
        titles: dict[str, list[str]] = defaultdict(list)
        counts: dict[str, int] = defaultdict(int)
        for company, title in rows:
            key = normalize_company(company)
            if not key or key in known:
                continue
            if key not in names or (len(company), company) < (len(names[key]), names[key]):
                names[key] = company
            counts[key] += 1
            if title not in titles[key] and len(titles[key]) < MAX_TITLES:
                titles[key].append(title)

        existing = set(s.scalars(select(DiscoveredCompany.name_key)))
        for key, name in names.items():
            stmt = insert(DiscoveredCompany).values(
                name_key=key,
                name=name,
                adzuna_postings=counts[key],
                titles=titles[key],
                last_seen_at=now,
            )
            s.execute(
                stmt.on_conflict_do_update(
                    index_elements=[DiscoveredCompany.name_key],
                    set_={
                        "adzuna_postings": stmt.excluded.adzuna_postings,
                        "titles": stmt.excluded.titles,
                        "last_seen_at": stmt.excluded.last_seen_at,
                    },
                )
            )
        report.seen = len(names)
        report.new = len(set(names) - existing)

        if known:
            report.added = len(
                s.scalars(
                    update(DiscoveredCompany)
                    .where(
                        DiscoveredCompany.name_key.in_(sorted(known)),
                        DiscoveredCompany.status != "added",
                    )
                    .values(status="added")
                    .returning(DiscoveredCompany.id)
                ).all()
            )
        s.commit()
    return report


def due(engine: Engine, limit: int, now: datetime | None = None) -> list[DiscoveredCompany]:
    """Employers to probe now: never checked, or not found long enough ago.

    Most Adzuna postings first, so the employers that matter most are checked first.
    """
    now = now or datetime.now(UTC)
    with Session(engine, expire_on_commit=False) as s:
        return list(
            s.scalars(
                select(DiscoveredCompany)
                .where(
                    or_(
                        DiscoveredCompany.status == "pending",
                        (DiscoveredCompany.status == "not_found")
                        & (DiscoveredCompany.checked_at < now - RECHECK_AFTER),
                    )
                )
                .order_by(DiscoveredCompany.adzuna_postings.desc(), DiscoveredCompany.name)
                .limit(limit)
            )
        )


@dataclass(frozen=True)
class Detection:
    status: str  # proposed, unconfirmed, not_found, or pending when a probe failed
    tried: tuple[str, ...]
    ats: str | None = None
    board_slug: str | None = None
    board_jobs: int | None = None
    matched_titles: int = 0


async def detect(client: PoliteClient, name: str, titles: Sequence[str]) -> Detection:
    """Find the employer's board. Stops at the first board that lists one of its titles.

    A 404 means "no board under this slug". Any other failure (timeout, 5xx, robots)
    leaves the employer ``pending`` so the next scan tries again.
    """
    wanted = {normalize_title(t) for t in titles}
    tried: list[str] = []
    best: Detection | None = None
    for ats in PROBE_ATS:
        adapter = ADAPTERS[ats]()
        client.configure_source(adapter.name, adapter.default_rate_per_second)
        for slug in slug_candidates(name):
            tried.append(f"{ats}:{slug}")
            try:
                postings = await adapter.fetch(client, CompanyTarget(name=name, board_slug=slug))
            except FetchError as exc:
                if exc.status_code == 404:
                    continue
                log.warning("discovery %s: %s:%s failed: %s", name, ats, slug, exc)
                return Detection("pending", tuple(tried))
            matched = len(wanted & {normalize_title(p.title) for p in postings})
            hit = Detection(
                "proposed" if matched else "unconfirmed",
                (),
                ats=ats,
                board_slug=slug,
                board_jobs=len(postings),
                matched_titles=matched,
            )
            if matched:
                return replace(hit, tried=tuple(tried))
            best = best or hit
    if best:
        return replace(best, tried=tuple(tried))
    return Detection("not_found", tuple(tried))


def save(engine: Engine, row_id: int, found: Detection, now: datetime | None = None) -> None:
    with Session(engine) as s:
        row = s.get_one(DiscoveredCompany, row_id)
        row.status = found.status
        row.ats, row.board_slug = found.ats, found.board_slug
        row.board_jobs, row.matched_titles = found.board_jobs, found.matched_titles
        row.tried = list(found.tried)
        if found.status != "pending":
            row.checked_at = now or datetime.now(UTC)
        s.commit()


async def scan(
    engine: Engine, limit: int = DEFAULT_LIMIT, client: PoliteClient | None = None
) -> ScanReport:
    """Collect new employers, then probe up to ``limit`` of them."""
    with tracer.start_as_current_span("discovery scan") as span:
        report = collect(engine)
        todo = due(engine, limit)
        async with client or PoliteClient() as http:
            for row in todo:
                found = await detect(http, row.name, row.titles)
                save(engine, row.id, found)
                report.checked += 1
                report.found[found.status] = report.found.get(found.status, 0) + 1
        span.set_attribute("jobops.discovery.seen", report.seen)
        span.set_attribute("jobops.discovery.checked", report.checked)
    return report


def proposals(engine: Engine, every: bool = False) -> list[DiscoveredCompany]:
    """Proposals to review (proposed first, then unconfirmed), or every row."""
    query = select(DiscoveredCompany)
    if not every:
        query = query.where(DiscoveredCompany.status.in_(("proposed", "unconfirmed")))
    with Session(engine) as s:
        rows = list(s.scalars(query))
    order = {"proposed": 0, "unconfirmed": 1}
    return sorted(rows, key=lambda r: (order.get(r.status, 2), -r.adzuna_postings, r.name))


def watchlist_line(row: DiscoveredCompany) -> str:
    """The line to paste under the ATS group in watchlist.yaml."""
    return f"  - {{name: {row.name}, board_slug: {row.board_slug}}}"


def reject(engine: Engine, name: str) -> bool:
    """Hide a proposal for good. Returns False when no employer has that name."""
    with Session(engine) as s:
        done = s.scalars(
            update(DiscoveredCompany)
            .where(DiscoveredCompany.name_key == normalize_company(name))
            .values(status="rejected")
            .returning(DiscoveredCompany.id)
        ).all()
        s.commit()
    return bool(done)


def render(rows: Sequence[DiscoveredCompany], every: bool = False) -> str:
    if not rows:
        return "no proposals yet: run `make discover` after Adzuna runs have found employers"
    lines: list[str] = []
    for r in rows:
        if r.status in ("proposed", "unconfirmed") and r.ats and r.board_slug:
            board = PUBLIC_BOARD_URL[r.ats].format(slug=r.board_slug)
            caution = "" if r.status == "proposed" else "  (no title matched: check it)"
            lines += [
                f"{r.name}: {r.ats} {board}{caution}",
                f"  {r.adzuna_postings} Adzuna postings, {r.board_jobs} jobs on the board, "
                f"{r.matched_titles} titles matched",
                f"  add under '{r.ats}:' in watchlist.yaml:",
                f"  {watchlist_line(r)}",
            ]
        elif every:
            lines.append(f"{r.name}: {r.status} ({r.adzuna_postings} Adzuna postings)")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="python -m jobops.discovery",
        description="Propose Adzuna employers for the watchlist; nothing is added on its own.",
    )
    sub = p.add_subparsers(dest="cmd", required=True)
    sp = sub.add_parser("scan", help="collect new employers and look for their boards")
    sp.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help="employers to probe")
    lp = sub.add_parser("list", help="show proposals to review")
    lp.add_argument("--all", action="store_true", help="every employer, any status")
    rp = sub.add_parser("reject", help="hide a proposal for good")
    rp.add_argument("name")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    from jobops.db import make_engine

    engine = make_engine()
    try:
        if a.cmd == "scan":
            r = asyncio.run(scan(engine, a.limit))
            found = ", ".join(f"{n} {k}" for k, n in sorted(r.found.items())) or "nothing"
            print(
                f"{r.seen} employers not in the watchlist ({r.new} new, {r.added} now added); "
                f"checked {r.checked}: {found}"
            )
            print("review with: make discover-list")
        elif a.cmd == "list":
            print(render(proposals(engine, a.all), a.all))
        elif not reject(engine, a.name):
            raise SystemExit(f"no discovered employer named {a.name!r}")
        else:
            print(f"rejected {a.name}")
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
