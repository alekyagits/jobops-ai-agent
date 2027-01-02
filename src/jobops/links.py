"""Close jobs that no board checks when their own page says they are gone (JOB-166).

A job from the board-check inbox, or one added by hand, is on no board that JobOps reads, so
``jobops.postings.lifecycle`` never closes it. Once a day, before the morning run, the worker opens
the link of each such job and reads what the page says:

* **closed**: it says so, such as "no longer accepting applications". The job closes at once.
* **gone**: page not found, or a redirect to a list of other jobs. It closes when the next check,
  at least ``CHECK_EVERY`` later, finds the same. So does a site on which every job seems closed:
  that is more often a change of the site than the truth.
* **open**: the page is there and names the job. A job that was closed here comes back.
* **unknown**: anything else, such as a block, an error or a page that needs JavaScript. Nothing
  changes.

The links come from outside, so this only connects to public addresses, follows robots.txt, also
after a redirect, and never opens the boards in ``jobops.manual.PASTE_ONLY``. It never goes around
a block. Nothing of a page is kept.

A person can say it too, with **Job closed** and **Put it back**. That counts more than the page,
which is then not opened any more. Closing hides a job from the lists; it deletes nothing, and an
application stays as it is.

``python -m jobops.links [--dry-run]`` runs it by hand.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import re
from collections import Counter, defaultdict
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import unquote, urlsplit

import httpx2 as httpx
from selectolax.lexbor import LexborHTMLParser
from sqlalchemy import ColumnElement, Engine, and_, exists, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import PERSONAL_SOURCES, LinkCheck, Posting, PostingSource
from jobops.manual import MAX_PAGE_BYTES, LinkError, PublicOnly, paste_only
from jobops.postings.lifecycle import MISSES_TO_CLOSE
from jobops.settings import get_settings
from jobops.sources.http import FetchError, PoliteClient, RobotsDisallowed

log = logging.getLogger(__name__)

type Result = Literal["open", "closed", "gone", "unknown"]

SOURCE = "link"
#: A job is not looked at again before this, whatever starts the check.
CHECK_EVERY = timedelta(hours=12)
#: How often in a row a page must be gone.
GONE_TO_CLOSE = 2
#: A closed job is looked at for this long, in case its page opens again.
REOPEN_WITHIN = timedelta(days=14)
#: With this many jobs on one site and none of them open, the site has probably changed.
MANY_ON_A_SITE = 5
SITES_AT_ONCE = 8
SECONDS_PER_LINK = 60.0

_JOB = (
    r"(?:job|position|role|vacancy|posting|listing|opening|opportunity)"
    r"(?: (?:posting|listing|opening|advert|ad))?"
)
_CLOSED = re.compile(
    r"no longer (?:accepting|taking) (?:new )?applications"
    rf"|this {_JOB} (?:is |has |was )?(?:now |been |already )*"
    r"(?:closed|expired|filled|removed|deactivated|no longer (?:available|active|open|live|posted))"
    r"|applications? (?:for this \w+ )?(?:are|is|have|has) (?:now |been )*closed",
    re.IGNORECASE,
)
#: "We tell you when this position is filled" says nothing about now.
_IF = re.compile(r"\b(?:if|once|when|whenever|until|unless|after|before|whether)\b", re.IGNORECASE)
_NOT_FOUND = re.compile(r"\b404\b|\b(?:page|job|position) (?:was )?not found\b", re.IGNORECASE)
_ASKS_TO_SIGN_IN = re.compile(r"log-?in|sign-?in|sign-?up|auth|captcha|challenge|consent", re.I)
_UNSEEN = (
    "script, style, template, noscript, [hidden], [aria-hidden='true'],"
    " [style*='display:none'], [style*='display: none']"
)


@dataclass(frozen=True)
class Verdict:
    result: Result
    reason: str


@dataclass(frozen=True)
class Link:
    posting_id: int
    title: str
    company: str
    url: str


# --- what a page says -------------------------------------------------------------------


def judge(title: str, url: str, response: httpx.Response) -> Verdict:
    """What the answer for ``url`` says about the job with this title."""
    page = LexborHTMLParser(response.text[:MAX_PAGE_BYTES])
    for node in page.css(_UNSEEN):
        node.decompose()
    text = _line(page.body.text(separator=" ") if page.body else "")
    heading = _line(" ".join(n.text(separator=" ") for n in page.css("title, h1")))

    status = response.status_code
    if status not in (200, 404, 410):
        return Verdict("unknown", f"HTTP {status}")
    final = str(response.url)
    moved = bool(response.history) and not _same_page(url, final)
    if moved and _ASKS_TO_SIGN_IN.search(urlsplit(final).path):
        return Verdict("unknown", "asks to sign in")
    # Another page can have closed jobs of its own
    if not (moved and _share(title, heading) < 1) and (said := _says_closed(text)):
        return Verdict("closed", said)
    if status != 200:
        return Verdict("gone", f"HTTP {status}")
    if _NOT_FOUND.search(heading):
        return Verdict("gone", "page not found")
    if moved and _share(title, heading) < 1:
        if _site(url) == _site(final):
            return Verdict("gone", "leads to another page")
        return Verdict("unknown", "leads to another site")
    if _share(title, f"{heading} {text}") < 0.6:
        return Verdict("unknown", "does not name the job")
    return Verdict("open", "names the job")


def _says_closed(text: str) -> str | None:
    for match in _CLOSED.finditer(text):
        if not _IF.search(text[max(0, match.start() - 40) : match.start()]):
            return match.group().lower()
    return None


def _same_page(url: str, final: str) -> bool:
    """A redirect to the same job: the last part of the address, or a number in it, is still
    there. Sites add a language, a title or "www."."""
    a, b = urlsplit(url), unquote(final).casefold()
    parts = [p for p in unquote(a.path).casefold().split("/") if p]
    marks = parts[-1:] + re.findall(r"\d{5,}", unquote(f"{a.path}?{a.query}"))
    return any(mark in b for mark in marks)


def _site(url: str) -> str:
    return (urlsplit(url).hostname or "").removeprefix("www.")


def _share(title: str, text: str) -> float:
    """How many of the title's words the text has, from 0 to 1."""
    words = set(re.findall(r"\w{2,}", title.casefold()))
    return len(words & set(re.findall(r"\w{2,}", text.casefold()))) / max(1, len(words))


def _line(text: str) -> str:
    return " ".join(text.split())


# --- opening the pages ------------------------------------------------------------------


class _Capped(httpx.AsyncByteStream):
    """Stops a page that never ends."""

    def __init__(self, inner: httpx.AsyncByteStream) -> None:
        self._inner = inner

    async def __aiter__(self) -> AsyncIterator[bytes]:
        size = 0
        async for part in self._inner:
            size += len(part)
            if size > MAX_PAGE_BYTES:
                raise httpx.ReadError("the page is too large")
            yield part

    async def aclose(self) -> None:
        await self._inner.aclose()


class _Small(httpx.AsyncBaseTransport):
    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        response = await self._inner.handle_async_request(request)
        if isinstance(response.stream, httpx.AsyncByteStream):
            response.stream = _Capped(response.stream)
        return response

    async def aclose(self) -> None:
        await self._inner.aclose()


async def _look(client: PoliteClient, link: Link) -> Verdict:
    try:
        async with asyncio.timeout(SECONDS_PER_LINK):
            response = await client.get(SOURCE, link.url)
    except RobotsDisallowed:
        return Verdict("unknown", "robots.txt does not allow it")
    except FetchError as exc:
        if exc.response is None:
            return Verdict("unknown", "could not be opened")
        response = exc.response
    except LinkError:  # not public, or a board that is never opened
        return Verdict("unknown", "is not opened")
    except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError):
        return Verdict("unknown", "could not be opened")
    return judge(link.title, link.url, response)


async def look_at(
    links: Sequence[Link], transport: httpx.AsyncBaseTransport | None = None
) -> dict[int, Verdict]:
    """What the pages say, by posting. One site gets one request at a time, a second apart."""
    sites: dict[str, list[Link]] = defaultdict(list)
    for link in links:
        sites[_site(link.url)].append(link)
    at_once = asyncio.Semaphore(SITES_AT_ONCE)

    async def one_site(links: list[Link]) -> dict[int, Verdict]:
        async with (
            at_once,
            PoliteClient(
                transport=PublicOnly(_Small(transport or httpx.AsyncHTTPTransport())),
                max_attempts=1,
                timeout_s=15.0,
                robots_on_redirects=True,
            ) as client,
        ):
            client.configure_source(SOURCE, 1.0)
            found = {link.posting_id: await _look(client, link) for link in links}
        seen = [v.result for v in found.values() if v.result != "unknown"]
        if len(seen) >= MANY_ON_A_SITE and "open" not in seen:
            log.warning("links: all %d jobs of one site look closed: %s", len(seen), links[0].url)
            return {
                i: replace(v, result="gone") if v.result == "closed" else v
                for i, v in found.items()
            }
        return found

    found = await asyncio.gather(
        *(one_site(group) for site, group in sites.items() if site and not paste_only(site))
    )
    return {posting_id: v for site in found for posting_id, v in site.items()}


# --- what follows from it ---------------------------------------------------------------


def _unchecked() -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    """For a query on ``Posting``: a person or the inbox added it, and no board lists it."""
    listing = exists().where(PostingSource.posting_id == Posting.id)
    return (
        listing.where(PostingSource.source.in_(PERSONAL_SOURCES)),
        ~listing.where(PostingSource.source.not_in(PERSONAL_SOURCES)),
    )


def due(engine: Engine, now: datetime) -> list[Link]:
    """The jobs on no board whose page was not looked at lately."""
    reported = exists().where(  # the inbox itself has not said that it is closed
        PostingSource.posting_id == Posting.id, PostingSource.missed_runs < MISSES_TO_CLOSE
    )
    query = (
        select(Posting.id, Posting.title, Posting.company_name, Posting.apply_url)
        .outerjoin(LinkCheck, LinkCheck.posting_id == Posting.id)
        .where(
            *_unchecked(),
            LinkCheck.person.is_(None),
            LinkCheck.checked_at.is_(None) | (LinkCheck.checked_at <= now - CHECK_EVERY),
            or_(
                Posting.status != "closed",
                and_(LinkCheck.closed, Posting.closed_at > now - REOPEN_WITHIN, reported),
            ),
        )
        .order_by(Posting.id)
    )
    with Session(engine) as s:
        return [Link(*row) for row in s.execute(query) if row.apply_url]


def record(engine: Engine, link: Link, verdict: Verdict, now: datetime) -> str | None:
    """Store a verdict. Returns "closed" or "reopened" when the job changed."""
    with Session(engine) as s:
        known = s.get(LinkCheck, link.posting_id, with_for_update=True)
        if known is None:
            known = LinkCheck(posting_id=link.posting_id, gone=0, closed=False)
            s.add(known)
        if known.person is not None:  # said a moment ago
            return None
        known.checked_at, known.result, known.reason = now, verdict.result, verdict.reason
        if verdict.result != "unknown":
            known.gone = known.gone + 1 if verdict.result == "gone" else 0
        changed = None
        if verdict.result == "closed" or known.gone >= GONE_TO_CLOSE:
            if _set_closed(s, link.posting_id, now):
                known.closed, changed = True, "closed"
        elif verdict.result == "open" and known.closed:
            known.closed = False
            changed = "reopened" if _set_open(s, link.posting_id) else None
        s.commit()
    return changed


def _set_closed(s: Session, posting_id: int, now: datetime) -> bool:
    done = update(Posting).where(
        Posting.id == posting_id, Posting.status != "closed", *_unchecked()
    )
    done = done.values(status="closed", closed_at=now).returning(Posting.id)
    return s.scalar(done) is not None


def _set_open(s: Session, posting_id: int) -> bool:
    done = update(Posting).where(Posting.id == posting_id, Posting.status == "closed")
    done = done.values(status="reposted", closed_at=None).returning(Posting.id)
    return s.scalar(done) is not None


def check_links(
    engine: Engine,
    dry_run: bool = False,
    transport: httpx.AsyncBaseTransport | None = None,
    now: datetime | None = None,
) -> Counter[str]:
    """Look at every job that is due. Returns how many had each result, and how many changed."""
    if not get_settings().jobops_link_check:
        return Counter()
    now = now or datetime.now(UTC)
    links = due(engine, now)
    verdicts = asyncio.run(look_at(links, transport))
    counts: Counter[str] = Counter()
    for link in links:
        verdict = verdicts.get(link.posting_id, Verdict("unknown", "is not opened"))
        counts[f"page {verdict.result}"] += 1
        if verdict.result in ("closed", "gone"):
            log.info(
                "links: posting %d, %s at %s: %s (%s)",
                link.posting_id,
                link.title,
                link.company,
                verdict.result,
                verdict.reason,
                extra={"posting_id": link.posting_id},
            )
        if not dry_run and (changed := record(engine, link, verdict, now)):
            counts[changed] += 1
    log.info(
        "links%s: %s",
        " (dry run)" if dry_run else "",
        ", ".join(f"{n} {what}" for what, n in sorted(counts.items())) or "nothing to check",
    )
    return counts


# --- what a person says -----------------------------------------------------------------


def say_closed(engine: Engine, posting_id: int, now: datetime) -> bool:
    """A person found the job closed. False for a job that a board lists: the board decides.

    The caller checks that the person may see the job. Needs the engine for everybody."""
    with Session(engine) as s:
        if not _set_closed(s, posting_id, now):
            return False
        _store(s, posting_id, person="closed", closed=True)
        s.commit()
    return True


def say_open(engine: Engine, posting_id: int) -> bool:
    """Take "closed" back. What the person said before is forgotten. What a page or the inbox said
    was wrong, so the page is not asked again."""
    with Session(engine) as s:
        if s.scalar(select(Posting.id).where(Posting.id == posting_id, *_unchecked())) is None:
            return False
        if not _set_open(s, posting_id):
            return False
        slip = s.scalar(select(LinkCheck.person).where(LinkCheck.posting_id == posting_id))
        _store(s, posting_id, person=None if slip == "closed" else "open", closed=False)
        s.commit()
    return True


def _store(s: Session, posting_id: int, **values: object) -> None:
    row = insert(LinkCheck).values(posting_id=posting_id, gone=0, **values)
    s.execute(row.on_conflict_do_update(index_elements=["posting_id"], set_=values | {"gone": 0}))


def main(argv: Sequence[str] | None = None) -> None:
    from jobops.db import make_engine
    from jobops.telemetry import configure_logging

    parser = argparse.ArgumentParser(
        prog="python -m jobops.links",
        description="Close jobs whose own page says they are gone (docs/runbooks/closed-links.md)",
    )
    parser.add_argument("--dry-run", action="store_true", help="show it, change nothing")
    args = parser.parse_args(argv)
    configure_logging()
    check_links(make_engine(), dry_run=args.dry_run)


if __name__ == "__main__":
    main()
