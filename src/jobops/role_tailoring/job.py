"""Role tailoring as LLM work (JOB-71). A task's key is ``<posting id>:<role>``.

The model gets the role's prompt file word for word as instructions, and the user message
from ``inputs`` as context. ``save`` then:

1. strips a code fence, parses the JSON and checks it against the schema;
2. puts back the locked facts and checks every number and skill (``guards``);
3. makes the PDF and checks it fills the pages the profile asks for (``resume.pages``).

A broken answer (steps 1 and 2) is sent back once with its problems; a second one is not
saved, and the raw answer goes to the log. A resume that is too long is sent back once to cut.
One that is too short is sent back once for more facts; if there are none, it is saved with
a warning, because a short true resume is better than a padded one.
The counts live on the class, since the MCP server makes a new job for every call.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, ClassVar, Never, cast

from pydantic import BaseModel, ConfigDict, model_validator
from sqlalchemy import Engine, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from jobops.db.models import (
    BaseResume,
    ExperienceEntry,
    Posting,
    Profile,
    RoleResume,
    TailorRequest,
)
from jobops.llm import Author, LLMJob, ResultRejected, UnknownTask
from jobops.postings.area import own_regions
from jobops.postings.work_rules import job_rules
from jobops.profiles import ResumeDetails
from jobops.resume_style import STYLES, format_region
from jobops.role_tailoring.guards import Locked, guard
from jobops.role_tailoring.inputs import data_bank, job_description, strip_contacts, user_message
from jobops.role_tailoring.matches import Matches, find_matches, left_out
from jobops.role_tailoring.prompts import (
    MissingPrompt,
    Role,
    UnknownRole,
    instructions,
    output_schema,
    role_of,
)
from jobops.role_tailoring.render import MIN_FILL, Fitted, fit
from jobops.role_tailoring.result import OutputInvalid, parse_output
from jobops.scoring.agent import find_open_posting, find_profile

log = logging.getLogger(__name__)

RAW_LOG_LIMIT = 4000
EXTRAS = (
    "target_job_title",
    "match_report",
    "keywords_added",
    "knockout_warnings",
    "questions_for_candidate",
    "change_log",
    "warnings",
)


class RoleAnswer(BaseModel):
    """A model's answer as it came: JSON text (perhaps in a code fence) or an object."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    raw: str

    @model_validator(mode="before")
    @classmethod
    def _wrap(cls, value: object) -> object:
        if isinstance(value, str):
            return {"raw": value}
        if isinstance(value, Mapping):
            given = cast(Mapping[str, Any], value)
            return dict(given) if set(given) == {"raw"} else {"raw": json.dumps(given)}
        return value


def task_key(posting_id: int | str, role: str) -> str:
    return f"{posting_id}:{role}"


def split_key(key: str) -> tuple[str, Role]:
    posting_id, _, role = key.partition(":")
    if not posting_id.isdigit():
        raise UnknownTask(f"no posting {posting_id!r}")
    try:
        return posting_id, role_of(role)
    except UnknownRole as exc:
        raise UnknownTask(str(exc)) from exc


def _job_text(posting: Posting) -> str:
    return f"{posting.title}\n{posting.description_text or ''}"


def _used(fitted: Fitted, wanted: int) -> str:
    pages = f"{wanted} page{'s' if wanted > 1 else ''}"
    return f"fills {fitted.fill * wanted:.1f} of {pages}, even with roomy spacing"


class RoleTailorJob(LLMJob[RoleAnswer]):
    """Tailor one profile's resume to a posting with a role's prompt pack."""

    kind = "role_tailor"
    instructions = "Tailor the resume with the role's prompt file; see instructions_for."

    _lock: ClassVar[threading.Lock] = threading.Lock()
    _invalid: ClassVar[set[tuple[str, str]]] = set()  # (profile, key) sent back once
    _too_long: ClassVar[set[tuple[str, str]]] = set()
    _thin: ClassVar[set[tuple[str, str]]] = set()

    def __init__(
        self,
        engine: Engine,
        profile: str,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._engine = engine
        self._slug = profile
        self._clock = clock

    @property
    def result_type(self) -> type[RoleAnswer]:
        return RoleAnswer

    @property
    def result_schema(self) -> Mapping[str, Any]:
        return output_schema()

    def instructions_for(self, key: str) -> str:
        role = split_key(key)[1]
        try:
            return instructions(role)
        except MissingPrompt as exc:
            raise UnknownTask(str(exc)) from exc

    def pending(self, limit: int) -> list[str]:
        """Always empty: the person picks the job and the role."""
        return []

    def context(self, key: str) -> Mapping[str, Any]:
        """The user message. Fails before any model work when there is no base resume."""
        posting_id, role = split_key(key)
        with Session(self._engine) as s:
            profile = find_profile(s, self._slug)
            posting = find_open_posting(s, posting_id)
            base = self._base_resume(s, profile, role)
            bank = s.scalars(
                select(ExperienceEntry).where(ExperienceEntry.profile_id == profile.id)
            ).all()
            rules = job_rules(
                posting.locations, posting.description_text, own_regions(profile.locations)
            )
            message = user_message(
                strip_contacts(base.text, profile.name),
                job_description(posting, rules),
                data_bank(bank),
            )
            region, pages = self._format(s, profile, posting)
            matches = find_matches(_job_text(posting), bank, base.text)
        self._forget(key)  # a new task starts with its retries unused
        return {
            "role": role,
            "message": message,
            "pages": pages,
            "region": region,
            "matches": matches.for_agent(),
        }

    def save(self, key: str, result: RoleAnswer, author: Author) -> None:
        posting_id, role = split_key(key)
        try:
            data = parse_output(result.raw)
        except OutputInvalid as exc:
            self._send_back(key, result.raw, exc.problems)
        with Session(self._engine) as s:
            profile = find_profile(s, self._slug)
            posting = find_open_posting(s, posting_id)
            base = self._base_resume(s, profile, role)
            if data["role"] != role:
                self._send_back(
                    key, result.raw, [f"role: the answer is for {data['role']!r}, not {role!r}"]
                )
            pages: int | None = None
            restored: list[str] = []
            region, wanted = self._format(s, profile, posting)
            tools: dict[str, list[str]] = {}
            if data["status"] == "ok":
                bank = s.scalars(
                    select(ExperienceEntry).where(ExperienceEntry.profile_id == profile.id)
                ).all()
                details = ResumeDetails.model_validate(profile.resume)
                locked = Locked(
                    profile.name,
                    details,
                    bank,
                    strip_contacts(base.text, profile.name),
                )
                checked = guard(data, locked)
                if checked.problems:
                    self._send_back(key, result.raw, checked.problems)
                restored = checked.restored
                fitted = fit(data["resume"], wanted, STYLES[region])
                pages = fitted.pages
                if pages > wanted:
                    self._too_long_once(key, pages, wanted)
                matches = find_matches(_job_text(posting), bank, base.text)
                unused = left_out(data["resume"], matches)
                short = fitted.last_page < MIN_FILL
                if short or unused:
                    self._thin_once(key, fitted, wanted, matches, unused)
                if short:
                    data["warnings"].append(
                        f"The resume {_used(fitted, wanted)}: the base resume and the bank have "
                        "no more to add."
                    )
                tools = {
                    "used": [t.name for t in matches.tools if t.name not in unused],
                    "left_out": unused,
                    "missing": list(matches.missing),
                }
            self._store(s, profile, posting, role, data, restored, tools, pages, region, author)
            s.commit()
        self._forget(key)
        for where in restored:
            log.info("role resume %s, posting %s: put back %s", self._slug, posting_id, where)
        log.info(
            "role resume saved: %s, posting %s, role %s, status %s",
            self._slug,
            posting_id,
            role,
            data["status"],
            extra={"posting_id": int(posting_id)},
        )

    # --- helpers --------------------------------------------------------------------------

    def _base_resume(self, s: Session, profile: Profile, role: Role) -> BaseResume:
        base = s.scalar(
            select(BaseResume).where(BaseResume.profile_id == profile.id, BaseResume.role == role)
        )
        if base is None:
            raise UnknownTask(
                f"no base resume for role {role!r}: add it under base_resumes in "
                f"profiles/{self._slug}.yaml (for example {role}: my-{role}.docx) and run "
                "`make profiles`"
            )
        return base

    @staticmethod
    def _format(s: Session, profile: Profile, posting: Posting) -> tuple[str, int]:
        """The country and the number of pages: what the person chose when they asked for the
        resume, or else the job's country and the length in their profile."""
        asked = s.execute(
            select(TailorRequest.region, TailorRequest.pages).where(
                TailorRequest.profile_id == profile.id, TailorRequest.posting_id == posting.id
            )
        ).one_or_none()
        region, pages = asked or (None, None)
        if region not in STYLES:
            region = format_region(posting.locations, profile.locations)
        return region, pages or ResumeDetails.model_validate(profile.resume).pages

    def _store(
        self,
        s: Session,
        profile: Profile,
        posting: Posting,
        role: Role,
        data: dict[str, Any],
        restored: list[str],
        tools: dict[str, list[str]],
        pages: int | None,
        region: str,
        author: Author,
    ) -> None:
        values: dict[str, Any] = {
            "role": role,
            "status": data["status"],
            "resume": data["resume"] if data["status"] == "ok" else {},
            "extras": {**{k: data[k] for k in EXTRAS}, "restored": restored, "tools": tools},
            "pages": pages,
            "region": region,
            "agent": author.agent,
            "model": author.model,
            "created_at": self._clock(),
        }
        s.execute(
            insert(RoleResume)
            .values(profile_id=profile.id, posting_id=posting.id, **values)
            .on_conflict_do_update(constraint="uq_role_resume_profile_id_posting_id", set_=values)
        )

    def _send_back(self, key: str, raw: str, problems: list[str]) -> Never:
        task = (self._slug, key)
        with self._lock:
            first = task not in self._invalid
            if first:
                self._invalid.add(task)
            else:
                self._invalid.discard(task)
        if first:
            raise ResultRejected(
                ["the answer is not valid; fix these and submit it once more", *problems]
            )
        log.warning(
            "role resume %s, task %s: still not valid after one retry, not saved: %s; "
            "raw answer: %s",
            self._slug,
            key,
            "; ".join(problems),
            raw[:RAW_LOG_LIMIT],
        )
        raise ResultRejected(
            [
                "the answer is still not valid after one retry, so nothing was saved",
                *problems,
                "start again with get_role_tailoring_task",
            ]
        )

    def _too_long_once(self, key: str, pages: int, wanted: int) -> None:
        task = (self._slug, key)
        with self._lock:
            first = task not in self._too_long
            if first:
                self._too_long.add(task)
            else:
                self._too_long.discard(task)
        if first:
            raise ResultRejected(
                [
                    f"Output rendered to {pages} pages; cut to {wanted}. Cut the weakest "
                    "bullets first, then old or unrelated roles, then less relevant projects, "
                    "and submit again"
                ]
            )
        raise ResultRejected(
            [
                f"still {pages} pages after one cut, so nothing was saved; start again with "
                "get_role_tailoring_task"
            ]
        )

    def _thin_once(
        self, key: str, fitted: Fitted, wanted: int, matches: Matches, unused: list[str]
    ) -> None:
        """Sends a resume back once when it is short or leaves out a matching tool."""
        task = (self._slug, key)
        with self._lock:
            if task in self._thin:
                return
            self._thin.add(task)
        problems: list[str] = []
        if unused:
            proof = {t.name: t.proof for t in matches.tools}
            named = [f"{x} ({', '.join(proof[x][:3])})" if proof[x] else x for x in unused]
            problems.append(
                "the job and the person's own data both name these tools, but the resume does "
                f"not: {'; '.join(named)}. Add each one to skills, and use the entries in "
                "brackets as bullets where they fit, in place of less relevant ones"
            )
        if fitted.last_page < MIN_FILL:
            problems.append(
                f"the resume {_used(fitted, wanted)}. Add true facts from the base resume and the "
                "bank that it leaves out: first the entries that prove tools the job asks for, "
                "then more bullets, then more projects. Do not pad, repeat or invent. If nothing "
                "is left to add, submit it again as it is"
            )
        raise ResultRejected(problems)

    def _forget(self, key: str) -> None:
        task = (self._slug, key)
        with self._lock:
            self._invalid.discard(task)
            self._too_long.discard(task)
            self._thin.discard(task)
