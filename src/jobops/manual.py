"""Jobs added by hand: pasted text, or read from a link (R7, JOB-48).

A pasted job becomes an ordinary ``SourcePosting`` with the source ``manual`` and takes the
same path as the rest: normalized, merged with a posting already stored for the same
company, title and places, pre-scored for its owner's profiles, and then offered to the agent. It
is stored even outside the target area, since a person chose it.

``read_link`` fills in the form from a link. It reads only the ``JobPosting`` data that
pages publish for search engines (schema.org JSON-LD), follows robots.txt through
``PoliteClient``, and never opens the job boards in ``PASTE_ONLY``: those are pasted as
text. It connects only to public addresses, also after a redirect, so a link cannot make
JobOps read something on this computer or network.
"""

from __future__ import annotations

import asyncio
import html
import ipaddress
import json
import logging
import re
import socket
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time
from time import time_ns
from typing import Any, cast
from urllib.parse import urlsplit

import httpx2 as httpx
from selectolax.lexbor import LexborHTMLParser
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from jobops.db.models import Posting
from jobops.posting_trace import Stage, trace_postings
from jobops.postings import from_source
from jobops.postings.dedupe import fingerprint, store_postings
from jobops.postings.schema import clean_html, html_to_text
from jobops.scoring.prescore import score_stale
from jobops.sources.base import SourcePosting
from jobops.sources.http import FetchError, PoliteClient, RobotsDisallowed

log = logging.getLogger(__name__)

SOURCE = "manual"
WORK_MODES = ("onsite", "hybrid", "remote")
#: Job boards that JobOps never fetches, with every subdomain and country site.
PASTE_ONLY = ("linkedin", "naukri", "indeed", "foundit", "instahyre")
LIMITS = {"title": 300, "company": 200, "location": 300, "url": 2000, "description": 100_000}
MIN_DESCRIPTION = 100
MAX_PAGE_BYTES = 5_000_000
COUNTRIES = {"in": "India", "ind": "India"}


@dataclass(frozen=True)
class JobForm:
    """What the person typed, or what was read from a link for them to check."""

    url: str = ""
    title: str = ""
    company: str = ""
    location: str = ""
    work_mode: str = ""
    posted: str = ""  # YYYY-MM-DD
    description: str = ""

    @classmethod
    def from_values(cls, values: Mapping[str, str]) -> JobForm:
        # Postgres cannot store NUL characters.
        return cls(
            **{
                name: values.get(name, "").replace("\x00", "").replace("\r\n", "\n").strip()
                for name in cls.__dataclass_fields__
            }
        )

    def problems(self, today: date) -> dict[str, str]:
        """What to fix before it can be added, by field."""
        found: dict[str, str] = {}
        if not self.title:
            found["title"] = "Enter the job title."
        if not self.company:
            found["company"] = "Enter the company name."
        if len(self.description) < MIN_DESCRIPTION:
            found["description"] = "Paste the full job description; scoring needs it."
        if self.url and not _is_web(self.url):
            found["url"] = "Enter a link that starts with https:// or http://, or leave it empty."
        if self.work_mode and self.work_mode not in WORK_MODES:
            found["work_mode"] = "Pick one of the work modes."
        if self.posted and not _valid_date(self.posted, today):
            found["posted"] = "Enter a date up to today, or leave it empty."
        for name, limit in LIMITS.items():
            if len(getattr(self, name)) > limit:
                found[name] = f"Shorten this to {limit:,} characters or fewer."
        return found


class LinkError(Exception):
    """A link that could not be read. The message is for the person."""


# --- adding ----------------------------------------------------------------------------


def add_job(engine: Engine, form: JobForm, now: datetime, user_id: int) -> int:
    """Store and pre-score a job whose form has no problems. Returns its posting id.

    Adding the same job again updates it; a job a company board already listed gets this
    as one more listing. Only this user sees that listing, and the job if nothing else
    lists it. Needs the engine for everybody: people cannot write shared postings.
    """
    posted = date.fromisoformat(form.posted) if form.posted else None
    posting = from_source(
        SourcePosting(
            source=SOURCE,
            external_id="",
            title=form.title,
            company=form.company,
            url=form.url,
            locations=(form.location,) if form.location else (),
            workplace_type=form.work_mode or None,
            posted_at=datetime.combine(posted, time(), UTC) if posted else None,
            description_html=html.escape(form.description).replace("\n", "<br>"),
        )
    )
    key = fingerprint(posting)
    started = time_ns()
    stored = store_postings(
        engine,
        [posting.model_copy(update={"external_id": f"{user_id}:{key}", "added_by": user_id})],
    )
    stages = [Stage("store", started, time_ns())]
    score_stale(engine, now=now)
    stages.append(Stage("prescore", stages[0].end, time_ns()))
    trace_postings(stored.touched, stages)
    with Session(engine) as s:
        posting_id = s.scalars(select(Posting.id).where(Posting.fingerprint == key)).one()
    log.info("added by hand: posting %d", posting_id, extra={"posting_id": posting_id})
    return posting_id


def _valid_date(text: str, today: date) -> bool:
    try:
        return date(2000, 1, 1) <= date.fromisoformat(text) <= today
    except ValueError:
        return False


def _is_web(url: str) -> bool:
    try:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and bool(parts.hostname)
    except ValueError:
        return False


# --- reading a link --------------------------------------------------------------------


def paste_only(host: str) -> bool:
    """``in.linkedin.com``, ``www.naukri.com`` or ``foundit.in``."""
    return any(label in PASTE_ONLY for label in host.lower().split("."))


async def _addresses(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    found = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(entry[4][0]) for entry in found]


class PublicOnly(httpx.AsyncBaseTransport):
    """Checks every request, redirects included, before it leaves this computer."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self._inner = inner

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        host = request.url.host
        if paste_only(host):
            raise LinkError("JobOps does not open this job board. Paste the job's text instead.")
        port = request.url.port or (443 if request.url.scheme == "https" else 80)
        try:
            addresses = await _addresses(host, port)
        except (OSError, UnicodeError):  # unknown, or not a possible host name
            raise LinkError("This link's website was not found. Check the link.") from None
        if not addresses or not all(ipaddress.ip_address(a).is_global for a in addresses):
            raise LinkError("This link does not lead to a public website.")
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


async def read_link(url: str, transport: httpx.AsyncBaseTransport | None = None) -> JobForm:
    """The job at a link, as far as its page describes it. Raises ``LinkError``."""
    if not _is_web(url) or len(url) > LIMITS["url"]:
        raise LinkError("Enter a link that starts with https:// or http://.")
    paste = "Paste the job's text instead."
    public = PublicOnly(transport or httpx.AsyncHTTPTransport())
    try:
        async with PoliteClient(
            transport=public, max_attempts=2, timeout_s=15.0, robots_on_redirects=True
        ) as client:
            client.configure_source(SOURCE, 1.0)
            response = await client.get(SOURCE, url)
    except RobotsDisallowed:
        raise LinkError(f"This website does not allow programs to read the page. {paste}") from None
    except FetchError as exc:
        status = f" (HTTP {exc.status_code})" if exc.status_code else ""
        raise LinkError(f"The page could not be opened{status}. {paste}") from None
    except (httpx.HTTPError, httpx.InvalidURL):  # such as too many redirects
        raise LinkError(f"The page could not be opened. {paste}") from None
    if len(response.content) > MAX_PAGE_BYTES:
        raise LinkError(f"The page is too large to read. {paste}")
    job = next(_job_postings(response.text), None)
    if job is None:
        raise LinkError(f"The page has no job details that JobOps can read. {paste}")
    return replace(_form(job), url=url)


def _job_postings(page: str) -> Iterator[dict[str, Any]]:
    """schema.org JobPosting objects in a page's JSON-LD blocks."""
    for script in LexborHTMLParser(page).css('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.text(), strict=False)
        except (ValueError, RecursionError):
            continue
        top = _list(data)
        for item in top + [g for d in top for g in _list(_dict(d).get("@graph"))]:
            if "JobPosting" in _list(_dict(item).get("@type")):
                yield _dict(item)


def _form(job: Mapping[str, Any]) -> JobForm:
    places = [p for p in map(_place, _list(job.get("jobLocation"))) if p]
    remote = "TELECOMMUTE" in _list(job.get("jobLocationType"))
    if remote:
        allowed = [_country(a) for a in _list(job.get("applicantLocationRequirements"))]
        places = [f"Remote, {c}" for c in allowed if c] or places
    description = html_to_text(clean_html(_unescaped(_text(job.get("description")))))
    return JobForm(
        title=_line(job.get("title")),
        company=_name(job.get("hiringOrganization")),
        location="; ".join(dict.fromkeys(places)),
        work_mode="remote" if remote else "",
        posted=_day(job.get("datePosted")),
        description=description or "",
    )


def _place(value: object) -> str:
    address = _dict(value).get("address")
    if isinstance(address, str):
        return _line(address)
    parts = _dict(address)
    names = [_line(parts.get("addressLocality")), _line(parts.get("addressRegion"))]
    return ", ".join(dict.fromkeys(n for n in [*names, _country(parts.get("addressCountry"))] if n))


def _name(value: object) -> str:
    """Schema.org allows plain text or an object with a name."""
    return _line(_dict(value).get("name")) or _line(value)


def _country(value: object) -> str:
    name = _name(value)
    return COUNTRIES.get(name.lower(), name)


def _day(value: object) -> str:
    match = re.match(r"\d{4}-\d{2}-\d{2}", _text(value))
    return match.group() if match else ""


def _unescaped(text: str) -> str:
    """Some pages escape the description's HTML a second time."""
    return html.unescape(text) if "<" not in text and "&lt;" in text else text


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _line(value: object) -> str:
    return " ".join(html.unescape(_text(value)).split())


def _list(value: object) -> list[Any]:
    if value is None:
        return []
    return cast("list[Any]", value) if isinstance(value, list) else [value]


def _dict(value: object) -> dict[str, Any]:
    return cast("dict[str, Any]", value) if isinstance(value, dict) else {}
