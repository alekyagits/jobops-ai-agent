"""Roles from the board-check inbox: a private GitHub repository with one JSON file per check
(JOB-150). Its ``SPEC.md`` describes the files; this reads ``schema_version`` 1.

``import_new`` runs every hour in the worker, or by hand with ``python -m jobops.ingest inbox``:

1. It lists the folder of each profile, such as ``runs-usa/*.json``, and downloads the files that
   ``inbox_run`` does not know, with a token that can only read that repository. Nothing else is
   fetched: a role's ``official_url`` is stored for the person's browser and not opened here.
   ``jobops.links`` looks once a day whether it still works.
2. A file is untrusted input. A file that is too large, broken, of another version or for another
   profile is rejected as a whole. A role that breaks the rules is skipped, the others count.
3. Each file is one transaction, the oldest first: all of it is imported, or nothing.

A role is known by company and ``req_id``, or else by ``official_url`` and title. Other sites list
the same job under other links, so without a ``req_id`` the same company, title and places are the
same role too.

A new role is linked to the posting a job board already gave us, or becomes a posting of its own
that only this person sees. What the check says about it goes to ``inbox_role``, not into the shared
posting. Its description is only used for a posting that nothing but the inbox lists.

The jobs are for everyone whose profile is named in ``JOBOPS_INBOX_PROFILE`` (JOB-160): each of them
gets a listing of their own, so nobody else sees the job. What the check says about it stays with
the person of the folder.

**An import never touches what the person did**, and it saves nothing for them (JOB-158). An open
role is in the list "From inbox" until it closes, unless the person applies to it or skips
it.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import logging
import re
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal, cast
from urllib.parse import quote, urlsplit

import httpx2 as httpx
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    ValidationError,
)
from sqlalchemy import ColumnElement, Engine, case, delete, exists, func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from jobops.db.models import (
    InboxRole,
    InboxRun,
    LinkCheck,
    Posting,
    PostingSource,
    Profile,
)
from jobops.posting_trace import Stage, Touched, trace_postings
from jobops.postings import NormalizedPosting, from_source
from jobops.postings.dedupe import add_listing, fingerprint, normalize_company, store_in
from jobops.postings.job_skills import index_jobs
from jobops.postings.lifecycle import MISSES_TO_CLOSE
from jobops.regions import REGIONS, regions_of
from jobops.settings import get_settings
from jobops.sources.base import SourcePosting, contract_failures

log = logging.getLogger(__name__)

SOURCE = "inbox"
API = "https://api.github.com"
SCHEMA_VERSION = 1
MAX_BYTES = 5 * 2**20
MAX_ROLES = 500
#: The list of files is GitHub's answer, not a file of the inbox: about 300 bytes for each.
MAX_LIST_BYTES = 8 * 2**20
FILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,150}\.json")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
#: Two imports at once would both add the same role ("INBX" in ASCII).
LOCK = 0x494E4258


class InboxError(Exception):
    """The inbox could not be read at all. The message never holds the token."""


class BadFile(Exception):
    """Why a whole file is rejected, without anything the file says."""


# --- what a file may hold ---------------------------------------------------------------


def _storable(value: str) -> str:
    """Postgres stores neither NUL nor half a surrogate pair, and JSON can hold both."""
    if "\x00" in value:
        raise ValueError("has a NUL character")
    try:
        value.encode()
    except UnicodeEncodeError:
        raise ValueError("is not valid text") from None
    return value


def _web_address(value: str) -> str:
    try:
        parts = urlsplit(value)
        good = parts.scheme in ("http", "https") and bool(parts.hostname)
        good = good and "@" not in parts.netloc
    except ValueError:
        good = False
    if not good or re.search(r"\s", value):
        raise ValueError("is not a web address")
    return value


def _written_date(value: object) -> object:
    """Without this a number would count as seconds since 1970."""
    if value is not None and not (
        isinstance(value, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value, re.ASCII)
    ):
        raise ValueError("is not a date like 2026-12-31")
    return value


_Trimmed = Annotated[
    str, StringConstraints(strict=True, strip_whitespace=True), AfterValidator(_storable)
]
Name = Annotated[_Trimmed, Field(min_length=1, max_length=200)]
Title = Annotated[_Trimmed, Field(min_length=1, max_length=300)]
Url = Annotated[_Trimmed, Field(max_length=2000), AfterValidator(_web_address)]
Text = Annotated[_Trimmed, Field(max_length=4000)]
Description = Annotated[_Trimmed, Field(max_length=20_000)]
Short = Annotated[_Trimmed, Field(max_length=300)]
Number = Annotated[_Trimmed, Field(max_length=200)]
Day = Annotated[date, BeforeValidator(_written_date)]
Amount = Annotated[float, Field(strict=True, ge=0, le=1e12, allow_inf_nan=False)]


class _Part(BaseModel):
    model_config = ConfigDict(extra="ignore", frozen=True, hide_input_in_errors=True)


class Salary(_Part):
    min: Amount | None = None
    max: Amount | None = None
    currency: Short | None = None
    period: Short | None = None
    note: Text | None = None


class Experience(_Part):
    min_years: Annotated[float, Field(strict=True, ge=0, le=60, allow_inf_nan=False)] | None = None
    note: Text | None = None


class Role(_Part):
    """One entry of ``roles``. Fields it does not name are ignored, as the spec asks."""

    company: Name
    title: Title
    official_url: Url
    fit: Literal["in_band", "stretch", "flagged", "second_tier"]
    status: Literal["live", "closed", "unverified"]
    last_verified: Day
    req_id: Number | None = None
    locations: Annotated[list[Short], Field(max_length=100)] | None = None
    salary: Salary | None = None
    experience: Experience | None = None
    sponsorship: Literal["unstated", "barred", "citizenship_or_clearance", "other"] | None = None
    rank: Annotated[int, Field(strict=True, ge=1, le=1_000_000)] | None = None
    first_seen: Day | None = None
    deadline: Day | None = None
    why: Text | None = None
    notes: Text | None = None
    #: Plain text. Sent once and again when it changes, so none means nothing new, not no text
    description: Description | None = None

    @property
    def company_key(self) -> str:
        return normalize_company(self.company)

    @property
    def identity(self) -> tuple[str, ...]:
        """What makes it the same role within a company. Many roles can share a search page."""
        return (self.req_id,) if self.req_id else (self.official_url, _same_title(self.title))


def _same_title(title: str) -> str:
    """Titles that differ only in case or spaces are the same."""
    return " ".join(title.casefold().split())


@dataclass(frozen=True)
class RunFile:
    run_id: str
    generated_at: datetime
    received: int
    roles: tuple[Role, ...]
    #: Which roles are left out, counted from 1, and why
    problems: tuple[str, ...]


def _no_constant(name: str) -> object:
    raise ValueError(f"{name} is not JSON")


def parse_file(body: bytes, profile: str, now: datetime) -> RunFile:
    """The roles of one file. Raises ``BadFile`` when none of it may be imported."""
    if len(body) > MAX_BYTES:
        raise BadFile(f"larger than {MAX_BYTES:,} bytes")
    try:
        raw: object = json.loads(body.decode("utf-8"), parse_constant=_no_constant)
    except (ValueError, RecursionError) as exc:
        raise BadFile(f"not valid JSON ({type(exc).__name__})") from None
    if not isinstance(raw, dict):
        raise BadFile("not a JSON object")
    data = cast("dict[str, object]", raw)
    version = data.get("schema_version")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise BadFile(f"schema_version is not {SCHEMA_VERSION}, the only one supported")
    run_id, entries = data.get("run_id"), data.get("roles")
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise BadFile("run_id is missing or not usable")
    if data.get("profile") != profile:
        raise BadFile("it is for another profile than its folder")
    made = data.get("generated_at")
    try:
        if not isinstance(made, str):
            raise ValueError
        generated_at = TypeAdapter(AwareDatetime).validate_python(made)
    except ValueError:
        raise BadFile("generated_at is not a time with its zone") from None
    if generated_at > now + timedelta(days=1):  # it would keep every later file from counting
        raise BadFile("generated_at is in the future")
    if not isinstance(entries, list):
        raise BadFile("roles is not a list")
    found = cast("list[object]", entries)
    if len(found) > MAX_ROLES:
        raise BadFile(f"more than {MAX_ROLES} roles")

    roles: list[Role] = []
    problems: list[str] = []
    seen: set[tuple[str, ...]] = set()
    for number, entry in enumerate(found, start=1):
        try:
            role = Role.model_validate(entry)
        except ValidationError as exc:
            what = "; ".join(
                f"{'.'.join(map(str, e['loc'])) or 'role'}: {e['msg']}"
                for e in exc.errors(include_url=False, include_input=False, include_context=False)
            )
            problems.append(f"role {number}: {what}")
            continue
        key = (role.company_key, *role.identity)
        if key in seen:
            problems.append(f"role {number}: the file already has a role with this identity")
            continue
        seen.add(key)
        roles.append(role)
    return RunFile(run_id, generated_at, len(found), tuple(roles), tuple(problems))


# --- importing one file -----------------------------------------------------------------


@dataclass
class Counts:
    """Each role counts at most once, so what is left of ``received`` did not change."""

    received: int = 0
    inserted: int = 0
    updated: int = 0
    closed: int = 0
    skipped: int = 0


@dataclass(frozen=True)
class FileResult:
    path: str
    counts: Counts = field(default_factory=Counts)
    run_id: str | None = None
    #: Why the whole file was not imported
    problem: str | None = None
    #: The roles that were skipped, and why
    problems: tuple[str, ...] = ()


@dataclass(frozen=True)
class Owner:
    profile_id: int
    user_id: int


def import_file(
    engine: Engine, path: str, file: RunFile, owner: Owner, now: datetime, dry_run: bool = False
) -> FileResult:
    """Import one parsed file in one transaction. A dry run does the same and takes it back.

    Raises ``BadFile`` when another file with this ``run_id`` was imported.
    """
    counts = Counts(received=file.received, skipped=len(file.problems))
    touched: list[Touched] = []
    started = time.time_ns()
    with Session(engine) as s:
        s.execute(select(func.pg_advisory_xact_lock(LOCK)))
        imported = InboxRun.path == path, InboxRun.result == "imported"
        if s.scalar(select(InboxRun.id).where(*imported)):
            return FileResult(path, run_id=file.run_id)  # by another process, just now
        if s.scalar(select(InboxRun.id).where(InboxRun.run_id == file.run_id)):
            raise BadFile("its run_id was already imported from another file")
        for role in file.roles:
            what = _import_role(s, role, file.generated_at, owner, touched)
            if what is not None:
                setattr(counts, what, getattr(counts, what) + 1)
        if dry_run:
            s.rollback()
        else:
            _record(s, path, now, "imported", file.run_id, counts=counts)
            s.commit()
    if not dry_run:
        trace_postings(touched, [Stage("store", started, time.time_ns())])
    return FileResult(path, counts, file.run_id, problems=file.problems)


def _record(
    s: Session,
    path: str,
    now: datetime,
    result: str,
    run_id: str | None = None,
    problem: str | None = None,
    counts: Counts | None = None,
) -> None:
    s.execute(delete(InboxRun).where(InboxRun.path == path))  # rejected before, and tried again
    s.add(
        InboxRun(
            path=path,
            run_id=run_id,
            result=result,
            problem=problem,
            at=now,
            **vars(counts or Counts()),
        )
    )


type Outcome = Literal["inserted", "updated", "closed"]


def _import_role(
    s: Session,
    role: Role,
    reported_at: datetime,
    owner: Owner,
    touched: list[Touched],
) -> Outcome | None:
    """What the role changed, or None."""
    known = _find_role(s, role, owner.profile_id)
    if known is None:
        posting_id = _posting_for(s, role, owner, touched)
        known = InboxRole(
            profile_id=owner.profile_id,
            posting_id=posting_id,
            company_key=role.company_key,
            title=role.title,
            reported_at=reported_at,
            **_facts(role),
        )
        s.add(known)
        s.flush()
        if role.status == "closed":
            _close(s, known)
        elif role.status == "live":
            _reopen(s, posting_id)
        return "inserted"

    if reported_at < known.reported_at:  # an older file that arrived late
        # Its description may be the only one: it is not sent again
        return "updated" if _describe(s, known.posting_id, role, only_missing=True) else None
    if role.status == "unverified":  # nobody could look, so nothing is known to have changed
        return None
    before = known.status
    facts = _facts(role)
    # Another site's copy: the company's own number, link and text win
    copy = bool(known.req_id and not role.req_id)
    if copy:
        if role.status == "closed" and role.official_url != known.official_url:
            return None  # it says nothing about the company's page
        facts |= {"req_id": known.req_id, "official_url": known.official_url}
    facts["last_verified"] = max(role.last_verified, known.last_verified)
    days = [day for day in (role.first_seen, known.first_seen) if day]
    facts["first_seen"] = min(days, default=None)
    changed = any(getattr(known, name) != value for name, value in facts.items())
    for name, value in facts.items():
        setattr(known, name, value)
    known.reported_at = reported_at
    s.flush()
    if role.status == "closed":
        if before != "closed":
            _close(s, known)
            return "closed"
        return "updated" if changed else None
    _update_posting(s, known, role)
    changed |= _describe(s, known.posting_id, role, only_missing=copy)
    if before == "closed":
        _reopen(s, known.posting_id)
    return "updated" if changed else None


def _facts(role: Role) -> dict[str, Any]:
    return {
        "req_id": role.req_id or None,
        "official_url": role.official_url,
        "fit": role.fit,
        "status": role.status,
        "sponsorship": role.sponsorship or "unstated",
        "rank": role.rank,
        "why": role.why or "",
        "notes": role.notes or "",
        "salary": role.salary.model_dump() if role.salary else None,
        "experience_note": role.experience.note or None if role.experience else None,
        "first_seen": role.first_seen,
        "last_verified": role.last_verified,
        "deadline": role.deadline,
    }


def _find_role(s: Session, role: Role, profile_id: int) -> InboxRole | None:
    """The same role in an earlier file: by ``req_id``, or else by ``official_url`` and title.

    A link can be the company's search page, which many roles share. So with another title it is
    another role. With another link, the same title and places are the same role, unless both have
    a number or several roles fit.
    """
    mine = InboxRole.profile_id == profile_id, InboxRole.company_key == role.company_key
    if role.req_id:
        found = s.scalars(select(InboxRole).where(*mine, InboxRole.req_id == role.req_id)).first()
        if found:
            return found
    at_link = s.scalars(
        select(InboxRole)
        .where(*mine, InboxRole.official_url == role.official_url)
        .order_by(InboxRole.id)
    ).all()
    if role.req_id:
        at_link = [r for r in at_link if r.req_id is None]  # its number was not known before
    title = _same_title(role.title)
    found = next((r for r in at_link if _same_title(r.title) == title), None)
    if found:
        return found
    alike = select(InboxRole).join(Posting, Posting.id == InboxRole.posting_id)
    alike = alike.where(*mine, Posting.fingerprint == fingerprint(_posting(role)))
    if role.req_id:
        alike = alike.where(InboxRole.req_id.is_(None))
    same = s.scalars(alike.limit(2)).all()
    return same[0] if len(same) == 1 else None


def _is_same_job(role: Role | InboxRole) -> Any:
    """For a query on ``PostingSource``: the listing has the role's own number or address."""
    same = PostingSource.url == role.official_url
    return same | (PostingSource.external_id == role.req_id) if role.req_id else same


def _posting_for(s: Session, role: Role, owner: Owner, touched: list[Touched]) -> int:
    """The posting of a new role: the one a board listed, or else a new one. The person's own
    listing is added either way, so that they see it whatever the board does."""
    identity = json.dumps([role.company_key, role.req_id or [role.official_url, role.title]])
    external_id = f"{owner.user_id}:{hashlib.sha256(identity.encode()).hexdigest()}"
    listed = s.execute(
        select(Posting.id, Posting.company_name)
        .join(PostingSource, PostingSource.posting_id == Posting.id)
        .where(_is_same_job(role), PostingSource.source.not_in(("manual", SOURCE)))
        .order_by(Posting.id)
    )
    posting_id = next(
        (id_ for id_, company in listed if normalize_company(company) == role.company_key), None
    )
    posting = _posting(role).model_copy(
        update={"external_id": external_id, "added_by": owner.user_id}
    )
    if posting_id is None:
        posting_id = s.scalar(select(Posting.id).where(Posting.fingerprint == fingerprint(posting)))
    if posting_id is not None:
        # Not stored again: a board's posting says more than the few facts we have
        add_listing(s, posting_id, SOURCE, external_id, role.official_url, owner.user_id)
        _describe(s, posting_id, role, only_missing=True)
        return posting_id
    touched += store_in(s, [posting]).touched
    return s.scalars(select(Posting.id).where(Posting.fingerprint == fingerprint(posting))).one()


def _posting(role: Role) -> NormalizedPosting:
    """The role as a posting, with what its description says about skills and work mode."""
    text = html.escape(role.description or "").replace("\n", "<br>")  # it is text, never HTML
    posting = from_source(
        SourcePosting(
            source=SOURCE,
            external_id="",
            title=role.title,
            company=role.company,
            url=role.official_url,
            locations=tuple(role.locations or ()),
            description_html=text or None,
        )
    )
    if role.experience and role.experience.min_years is not None:
        years = {"experience_min": role.experience.min_years, "experience_max": None}
        posting = posting.model_copy(update=years)
    return posting


def _only_inbox() -> ColumnElement[bool]:
    """Nothing but the inbox lists the posting, so its content is ours to change."""
    return ~exists().where(PostingSource.posting_id == Posting.id, PostingSource.source != SOURCE)


def _describe(s: Session, posting_id: int, role: Role, only_missing: bool = False) -> bool:
    """Give the posting the role's description, if it has a new one. Returns whether it did."""
    if not role.description:
        return False
    new = _posting(role)
    values: dict[str, Any] = {
        "description_html": new.description_html,
        "description_text": new.description_text,
        "skills": list(new.skills),
    }
    if new.work_mode != "unknown":
        values["work_mode"] = new.work_mode
    if new.experience_min is not None or new.experience_max is not None:
        values |= {"experience_min": new.experience_min, "experience_max": new.experience_max}
    old = Posting.description_text
    outdated = old.is_(None) if only_missing else old.is_distinct_from(new.description_text)
    done = s.scalar(
        update(Posting)
        .where(Posting.id == posting_id, _only_inbox(), outdated)
        .values(values)
        .returning(Posting.id)
    )
    if done is None:
        return False
    index_jobs(s, [posting_id])
    return True


def _update_posting(s: Session, known: InboxRole, role: Role) -> None:
    """New facts for a posting that nothing but the inbox lists."""
    values: dict[str, Any] = {"apply_url": known.official_url, "last_seen_at": func.now()}
    if role.locations:
        values["locations"] = list(_posting(role).locations)
    if role.experience and role.experience.min_years is not None:
        values |= {"experience_min": role.experience.min_years, "experience_max": None}
    s.execute(update(Posting).where(Posting.id == known.posting_id, _only_inbox()).values(values))


def _close(s: Session, known: InboxRole) -> None:
    """The company's page says it is gone. The posting stays open while another live role shares
    it, or another listing does that is not this very job. An application stays as it is."""
    other_role = exists().where(
        InboxRole.posting_id == Posting.id, InboxRole.id != known.id, InboxRole.status != "closed"
    )
    other_listing = exists().where(
        PostingSource.posting_id == Posting.id,
        PostingSource.source != SOURCE,
        PostingSource.missed_runs < MISSES_TO_CLOSE,
        ~_is_same_job(known),
    )
    s.execute(
        update(Posting)
        .where(
            Posting.id == known.posting_id, Posting.status != "closed", ~other_role, ~other_listing
        )
        .values(status="closed", closed_at=func.now())
    )


def _reopen(s: Session, posting_id: int) -> None:
    """Not when its own page or a person says that it is closed: that is newer (JOB-166)."""
    found_closed = exists().where(LinkCheck.posting_id == Posting.id, LinkCheck.closed)
    s.execute(
        update(Posting)
        .where(Posting.id == posting_id, Posting.status == "closed", ~found_closed)
        .values(status="reposted", closed_at=None)
    )


# --- for everyone the inbox is for ------------------------------------------------------

#: What the inbox calls a region, where it is not the name in ``jobops.regions``
FOLDER_REGIONS = {"usa": "us"}


def share(engine: Engine, owners: Mapping[str, Owner]) -> int:
    """Give each owner a listing of every job from the inbox, and each job a country. ``owners`` has
    who each folder is for. Returns how many listings and jobs changed. Safe to repeat."""
    with Session(engine) as s:
        s.execute(select(func.pg_advisory_xact_lock(LOCK)))
        changed = sum(_place(s, name, owner.profile_id) for name, owner in owners.items())
        changed += _list_for_all(s, {owner.user_id for owner in owners.values()})
        _mark_closed(s)
        s.commit()
    return changed


def _place(s: Session, folder: str, profile_id: int) -> int:
    """A job whose places name no country we know is in the country of its folder."""
    region = REGIONS.get(FOLDER_REGIONS.get(folder, folder))
    if region is None:
        return 0
    reported = exists().where(
        InboxRole.posting_id == Posting.id, InboxRole.profile_id == profile_id
    )
    placed = 0
    for posting in s.scalars(select(Posting).where(reported, _only_inbox())):
        if not regions_of(posting.locations):
            posting.locations = [*posting.locations, region.country]
            placed += 1
    s.flush()
    return placed


def _list_for_all(s: Session, users: Collection[int]) -> int:
    listings = s.scalars(
        select(PostingSource)
        .where(PostingSource.source == SOURCE, PostingSource.added_by.in_(users))
        .order_by(PostingSource.id)
    ).all()
    has = {(row.posting_id, row.added_by) for row in listings}
    known = {row.external_id for row in listings}
    added = 0
    for row in listings:
        for user_id in users:
            # The same role in the other person's own file has this very id
            external_id = f"{user_id}:{row.external_id.partition(':')[2]}"
            if (row.posting_id, user_id) in has or external_id in known:
                continue
            add_listing(s, row.posting_id, SOURCE, external_id, row.url, user_id)
            has.add((row.posting_id, user_id))
            known.add(external_id)
            added += 1
    return added


def _mark_closed(s: Session) -> None:
    """A listing whose roles are all closed counts as missed, like one a board no longer has. It
    tells everyone, also those who cannot see the role."""
    still_open = exists().where(
        InboxRole.posting_id == PostingSource.posting_id, InboxRole.status != "closed"
    )
    misses = case((still_open, 0), else_=MISSES_TO_CLOSE)
    s.execute(
        update(PostingSource)
        .where(PostingSource.source == SOURCE, PostingSource.missed_runs != misses)
        .values(missed_runs=misses)
    )


# --- reading the repository -------------------------------------------------------------


@dataclass(frozen=True)
class Listed:
    path: str
    sha: str
    size: int


class Repository:
    """The files of the inbox over GitHub's API, read-only. Use it in a ``with`` statement.

    Redirects are not followed, so the token goes to GitHub's API and nowhere else.
    """

    def __init__(self, repo: str, token: str, transport: httpx.BaseTransport | None = None) -> None:
        self._base = f"{API}/repos/{repo}"
        self._http = httpx.Client(
            headers={
                "Authorization": f"Bearer {token}",
                "User-Agent": "jobops",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=get_settings().jobops_http_timeout_s,
            follow_redirects=False,
            transport=transport,
        )

    def __enter__(self) -> Repository:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._http.close()

    def _get(self, path: str, accept: str, most: int) -> bytes:
        try:
            with self._http.stream("GET", self._base + path, headers={"Accept": accept}) as answer:
                if answer.status_code != 200:
                    raise InboxError(f"GitHub answered HTTP {answer.status_code}")
                body = bytearray()
                for part in answer.iter_bytes():
                    body += part
                    if len(body) > most:
                        raise BadFile(f"larger than {most:,} bytes")
                return bytes(body)
        except httpx.HTTPError as exc:
            raise InboxError(f"GitHub could not be reached ({type(exc).__name__})") from None

    def files(self, folder: str) -> list[Listed]:
        """Every ``*.json`` directly in the folder, on the default branch."""
        try:
            answer = json.loads(
                self._get(
                    f"/git/trees/HEAD:{quote(folder, safe='')}",
                    "application/vnd.github+json",
                    MAX_LIST_BYTES,
                )
            )
            if answer["truncated"]:
                raise InboxError(f"the folder {folder} has too many files for one list")
            return [
                Listed(f"{folder}/{f['path']}", str(f["sha"]), int(f["size"]))
                for f in answer["tree"]
                if f["type"] == "blob" and FILE_NAME.fullmatch(f["path"])
            ]
        except (BadFile, ValueError, KeyError, TypeError):
            raise InboxError("GitHub's list of files could not be read") from None

    def read(self, file: Listed) -> bytes:
        if file.size > MAX_BYTES:
            raise BadFile(f"larger than {MAX_BYTES:,} bytes")
        return self._get(f"/git/blobs/{file.sha}", "application/vnd.github.raw+json", MAX_BYTES)


def import_new(
    engine: Engine,
    dry_run: bool = False,
    retry: bool = False,
    transport: httpx.BaseTransport | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> list[FileResult]:
    """Import every file that was not dealt with yet; with ``retry`` the rejected ones too.

    Does nothing while the inbox is off. A file or a folder that fails is logged and the others go
    on. Raises ``InboxError`` when no folder could be read.
    """
    settings = get_settings()
    if not settings.inbox_on:
        return []
    now = clock()
    results: list[FileResult] = []
    failed: list[InboxError] = []
    token = settings.jobops_inbox_token.get_secret_value()
    with Repository(settings.jobops_inbox_repo, token, transport) as repository:
        for name, slug in settings.inbox_profiles.items():
            try:
                results += _import_folder(engine, repository, name, slug, dry_run, retry, now)
            except InboxError as exc:  # tried again next time
                _alert("runs-%s was not read: %s", name, exc)
                results.append(FileResult(f"runs-{name}", problem=str(exc)))
                failed.append(exc)
    if len(failed) == len(settings.inbox_profiles):
        raise failed[0]
    if not dry_run:
        shared = _share(engine, settings.inbox_profiles)
        if shared or any(r.problem is None for r in results):
            _score(engine, now)
    return results


def _share(engine: Engine, profiles: Mapping[str, str]) -> int:
    owners: dict[str, Owner] = {}
    for name, slug in profiles.items():
        with suppress(InboxError):  # the import has said that there is no such profile
            owners[name] = _owner(engine, slug)
    try:
        return share(engine, owners)
    except SQLAlchemyError as exc:  # nothing of it was stored; tried again next time
        _alert("the jobs were not shared: %s", type(exc).__name__)
        return 0


def _alert(message: str, *args: object) -> None:
    log.error("ALERT inbox: " + message, *args, extra={"alert": "inbox", "source": SOURCE})


def _import_folder(
    engine: Engine,
    repository: Repository,
    name: str,
    slug: str,
    dry_run: bool,
    retry: bool,
    now: datetime,
) -> list[FileResult]:
    """The new files of ``runs-<name>``, for the profile ``slug``."""
    owner = _owner(engine, slug)
    results: list[FileResult] = []
    parsed: list[tuple[str, RunFile]] = []

    def reject(path: str, exc: BadFile) -> None:
        _alert("%s was rejected: %s", path, exc)
        results.append(FileResult(path, problem=str(exc)))
        if not dry_run:
            contract_failures.add(1, {"source": SOURCE})
            with Session(engine) as s:
                _record(s, path, now, "rejected", problem=str(exc))
                s.commit()

    done = _done(engine, retry)
    for listed in repository.files(f"runs-{name}"):
        if listed.path in done:
            continue
        try:
            parsed.append((listed.path, parse_file(repository.read(listed), name, now)))
        except BadFile as exc:
            reject(listed.path, exc)
        except InboxError as exc:  # tried again next time
            _alert("%s was not read: %s", listed.path, exc)
            results.append(FileResult(listed.path, problem=str(exc)))

    # By time, not by name: "evening" comes before "morning" in the alphabet
    for path, file in sorted(parsed, key=lambda item: (item[1].generated_at, item[0])):
        try:
            result = import_file(engine, path, file, owner, now, dry_run)
        except BadFile as exc:
            reject(path, exc)
            continue
        except SQLAlchemyError as exc:  # nothing of it was stored; tried again next time
            _alert("%s was not imported: %s", path, type(exc).__name__)
            results.append(FileResult(path, problem="the database refused it; see the log"))
            continue
        results.append(result)
        for problem in result.problems:
            log.warning("inbox: %s: skipped %s", path, problem)
        log.info(
            "inbox: %s%s: %s",
            path,
            " (dry run)" if dry_run else "",
            ", ".join(f"{n} {what}" for what, n in vars(result.counts).items()),
        )
    return results


def _owner(engine: Engine, slug: str) -> Owner:
    with Session(engine) as s:
        row = s.execute(select(Profile.id, Profile.user_id).where(Profile.slug == slug)).first()
    if row is None:
        raise InboxError(f"there is no profile {slug!r}; see JOBOPS_INBOX_PROFILE")
    return Owner(row.id, row.user_id)


def _done(engine: Engine, retry: bool) -> set[str]:
    query = select(InboxRun.path)
    if retry:
        query = query.where(InboxRun.result == "imported")
    with Session(engine) as s:
        return set(s.scalars(query))


def _score(engine: Engine, now: datetime) -> None:
    """The job page needs a score. The roles are stored, so an error only waits for the next run."""
    from jobops.scoring.prescore import score_stale  # local: it imports postings

    try:
        score_stale(engine, now=now)
    except Exception:
        log.exception("inbox: pre-scoring failed")


# --- showing it -------------------------------------------------------------------------

FIT_LABELS = {
    "in_band": "In band",
    "stretch": "Stretch",
    "flagged": "Flagged",
    "second_tier": "Second tier",
}
SPONSORSHIP_LABELS = {
    "unstated": "Not stated",
    "barred": "No sponsorship",
    "citizenship_or_clearance": "Citizenship or clearance needed",
    "other": "See the notes",
}


def board_check(engine: Engine, profile_id: int, posting_id: int) -> InboxRole | None:
    """What the board check says about a job: the newest open role, if several share it."""
    with Session(engine, expire_on_commit=False) as s:
        return s.scalars(
            select(InboxRole)
            .where(InboxRole.profile_id == profile_id, InboxRole.posting_id == posting_id)
            .order_by(InboxRole.status == "closed", InboxRole.reported_at.desc(), InboxRole.id)
            .limit(1)
        ).first()


def fits(engine: Engine, profile_id: int) -> dict[int, str]:
    """The fit label of every job from the inbox, by posting."""
    with Session(engine) as s:
        rows = s.execute(
            select(InboxRole.posting_id, InboxRole.fit)
            .where(InboxRole.profile_id == profile_id)
            .order_by((InboxRole.status == "closed").desc(), InboxRole.reported_at, InboxRole.id)
        )
        return {posting_id: FIT_LABELS[fit] for posting_id, fit in rows}


def salary_text(salary: Mapping[str, Any] | None) -> str:
    """``USD 174,000 to 240,000 per year (San Francisco)``."""
    if not salary:
        return ""
    amounts = [f"{salary[k]:,.0f}" for k in ("min", "max") if salary.get(k) is not None]
    text = " to ".join(dict.fromkeys(amounts))
    if text:
        text = " ".join(p for p in (salary.get("currency"), text) if p)
        text += f" per {salary['period']}" if salary.get("period") else ""
    note = salary.get("note")
    return f"{text} ({note})" if text and note else text or note or ""


# --- by hand ----------------------------------------------------------------------------


def main(argv: Sequence[str] | None = None) -> None:
    p = argparse.ArgumentParser(
        prog="python -m jobops.ingest inbox",
        description="Import the new files of the board-check inbox (docs/runbooks/inbox.md)",
    )
    p.add_argument("--dry-run", action="store_true", help="show the counts, store nothing")
    p.add_argument("--retry", action="store_true", help="also read rejected files again")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")

    if not get_settings().inbox_on:
        raise SystemExit(
            "The inbox is off: set JOBOPS_INBOX_ENABLED=true, JOBOPS_INBOX_REPO and "
            "JOBOPS_INBOX_TOKEN in .env (docs/runbooks/inbox.md)"
        )
    from jobops.db import make_engine
    from jobops.telemetry import setup_telemetry

    setup_telemetry()
    engine = make_engine()
    try:
        results = import_new(engine, a.dry_run, a.retry)
    except InboxError as exc:
        raise SystemExit(f"The inbox was not read: {exc}") from None
    finally:
        engine.dispose()
    if not results:
        print("nothing new")
    for r in results:
        counts = ", ".join(f"{n} {name}" for name, n in vars(r.counts).items())
        print(f"{r.path}: {f'not imported: {r.problem}' if r.problem else counts}")
        for problem in r.problems:
            print(f"  skipped {problem}")
    if a.dry_run:
        print("dry run: nothing was stored")
    if any(r.problem for r in results):
        raise SystemExit(1)
