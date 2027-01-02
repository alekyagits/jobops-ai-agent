"""Shared ingestion tables: company, run, raw_fetch.

Status-like columns are plain strings guarded by CHECK constraints rather than Postgres
enums, so adding a value later is a one-line migration.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    false,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

# Stable constraint names, so Alembic autogenerate and downgrades stay predictable.
NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}

ATS_VALUES = (
    "greenhouse",
    "lever",
    "ashby",
    "smartrecruiters",
    "workable",
    "keka",
    "eightfold",
    "oracle",
    "sitemap",
    "unknown",
)
RUN_STATUSES = ("running", "succeeded", "partial", "failed")
RUN_TRIGGERS = ("scheduled", "catch_up", "manual")
POSTING_STATUSES = ("new", "updated", "reposted", "closed")
#: Sources of a listing that belongs to one person, who alone sees it: a job they added by hand,
#: or one from their board-check inbox (JOB-150).
PERSONAL_SOURCES = ("manual", "inbox")
LINK_RESULTS = ("open", "closed", "gone", "unknown")
WORK_MODES = ("onsite", "hybrid", "remote", "unknown")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class User(Base):
    """A person who uses JobOps (JOB-100). ``user`` alone is a reserved word in SQL."""

    __tablename__ = "app_user"
    __table_args__ = (
        CheckConstraint("email = lower(email)", name="email"),
        CheckConstraint("NOT (is_admin AND closed_at IS NOT NULL)", name="open_admin"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    #: The Google address invited to sign in (JOB-101); empty: nobody can
    email: Mapped[str | None] = mapped_column(String(254), unique=True)
    #: The permanent id of the Google account, from its first sign-in on
    google_sub: Mapped[str | None] = mapped_column(String(255), unique=True)
    #: May use the Users page (JOB-128). Only a command can change it
    is_admin: Mapped[bool] = mapped_column(Boolean, server_default="false")
    #: Access was removed: nobody signs in, and the data is deleted some time later
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AccessRequest(Base):
    """Someone who wants an account (``jobops.joining``, JOB-128). ``token_hash`` is of the
    link in their email; once it is used, ``proven_at`` is set and the admin can answer."""

    __tablename__ = "access_request"
    __table_args__ = (
        CheckConstraint("email = lower(email)", name="email"),
        Index(
            "uq_access_request_proven_email",
            "email",
            unique=True,
            postgresql_where=text("proven_at IS NOT NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(254))
    password_hash: Mapped[str | None] = mapped_column(String(200))
    google_sub: Mapped[str | None] = mapped_column(String(255))
    token_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    proven_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class AccountEvent(Base):
    """Who changed which account, and when (JOB-128). Names only, so that it can stay when
    an account is deleted."""

    __tablename__ = "account_event"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    happened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(64))
    subject: Mapped[str] = mapped_column(String(64))


class UserSession(Base):
    """One browser that is signed in (JOB-101). Only a hash of its cookie is kept."""

    __tablename__ = "user_session"
    __table_args__ = (Index("ix_user_session_user_id", "user_id"),)

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UserPassword(Base):
    """The password of a user who has one, as a slow hash (``jobops.passwords``, JOB-122)."""

    __tablename__ = "user_password"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("app_user.id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    password_hash: Mapped[str] = mapped_column(String(200))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class EmailLink(Base):
    """A link sent by email that works once (JOB-122). ``password_hash`` is the password
    chosen at sign-up; it counts only once the link is used."""

    __tablename__ = "email_link"
    __table_args__ = (
        CheckConstraint(
            "(purpose = 'activate') = (password_hash IS NOT NULL)"
            " AND purpose IN ('activate', 'reset')",
            name="purpose",
        ),
        Index("ix_email_link_user_id", "user_id"),
    )

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"))
    purpose: Mapped[str] = mapped_column(String(16))
    password_hash: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SignInTry(Base):
    """One try to use a password, to limit guessing (JOB-122). ``key`` is a hash of the
    address or link, whether or not it exists."""

    __tablename__ = "sign_in_try"
    __table_args__ = (Index("ix_sign_in_try_key", "key"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    key: Mapped[str] = mapped_column(String(64))
    tried_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Authenticator(Base):
    """The authenticator app of a user (``jobops.second_step``, JOB-123). ``secret`` is
    encrypted; a code of ``last_step`` or earlier was used already."""

    __tablename__ = "authenticator"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("app_user.id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    secret: Mapped[str] = mapped_column(String(200))
    last_step: Mapped[int] = mapped_column(BigInteger)
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class BackupCode(Base):
    """A code for a user without their phone; using it deletes it (JOB-123)."""

    __tablename__ = "backup_code"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("app_user.id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    code_hash: Mapped[str] = mapped_column(String(64), primary_key=True)


class PendingSignIn(Base):
    """A sign-in after its first step, which opens no page yet (JOB-123). ``new_secret`` is
    the encrypted secret of the app to connect, for a user who has none."""

    __tablename__ = "pending_sign_in"
    __table_args__ = (Index("ix_pending_sign_in_user_id", "user_id"),)

    token_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"))
    new_secret: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Onboarding(Base):
    """What a new user picked and uploaded, before they have a profile (JOB-103).

    ``locations`` are written as in ``Profile``. Of the resume only the text is kept.
    """

    __tablename__ = "onboarding"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("app_user.id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    region: Mapped[str] = mapped_column(String(32))
    locations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB)
    resume_text: Mapped[str | None] = mapped_column(Text)
    #: The fields of the check page, once the person saved them (``jobops.details``)
    draft: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AgentKey(Base):
    """The key a user's agent sends to the MCP server, as a hash (JOB-101)."""

    __tablename__ = "agent_key"

    user_id: Mapped[int] = mapped_column(
        ForeignKey("app_user.id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


MAILBOX_PROBLEMS = ("refused", "unreachable", "unreadable")


class ConnectedMailbox(Base):
    """The mailbox a user connected (``jobops.own_mailbox``, JOB-147). ``password`` is an app
    password, encrypted. ``problem`` says why the latest check failed."""

    __tablename__ = "connected_mailbox"
    __table_args__ = (CheckConstraint(_in("problem", MAILBOX_PROBLEMS), name="problem"),)

    user_id: Mapped[int] = mapped_column(
        ForeignKey("app_user.id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    address: Mapped[str] = mapped_column(String(254))
    password: Mapped[str] = mapped_column(String(200))
    connected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    problem: Mapped[str | None] = mapped_column(String(16))


class Company(Base):
    """A company we collect postings from; shared across profiles."""

    __tablename__ = "company"
    __table_args__ = (
        CheckConstraint(_in("ats", ATS_VALUES), name="ats"),
        UniqueConstraint("ats", "board_slug", name="uq_company_ats_board_slug"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True)
    careers_url: Mapped[str | None] = mapped_column(Text)
    ats: Mapped[str] = mapped_column(String(32), default="unknown", server_default="unknown")
    board_slug: Mapped[str | None] = mapped_column(String(200))
    watchlist: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    #: Fetched only when one of these regions is on (``jobops.regions``); empty: always
    regions: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class Run(Base):
    """One pipeline run. `counts` maps source -> {"fetched", "new", "errors"}."""

    __tablename__ = "run"
    __table_args__ = (
        CheckConstraint(_in("status", RUN_STATUSES), name="status"),
        CheckConstraint(_in("trigger", RUN_TRIGGERS), name="trigger"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="running", server_default="running")
    trigger: Mapped[str] = mapped_column(
        String(16), default="scheduled", server_default="scheduled"
    )
    counts: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")

    raw_fetches: Mapped[list[RawFetch]] = relationship(
        back_populates="run", cascade="all, delete-orphan", passive_deletes=True
    )


class RawFetch(Base):
    """Raw response from one source call, stored before parsing so runs can be replayed.

    Rows older than ``JOBOPS_RAW_RETENTION_DAYS`` (default: the 14-day retention) are
    deleted by the retention job.
    """

    __tablename__ = "raw_fetch"
    __table_args__ = (
        Index("ix_raw_fetch_run_id_source", "run_id", "source"),
        Index("ix_raw_fetch_fetched_at", "fetched_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    run_id: Mapped[int] = mapped_column(ForeignKey("run.id", ondelete="CASCADE"))
    company_id: Mapped[int | None] = mapped_column(ForeignKey("company.id", ondelete="SET NULL"))
    source: Mapped[str] = mapped_column(String(32))
    url: Mapped[str] = mapped_column(Text)
    status_code: Mapped[int] = mapped_column(Integer)
    content_type: Mapped[str | None] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    body_sha256: Mapped[str] = mapped_column(String(64))
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    run: Mapped[Run] = relationship(back_populates="raw_fetches")


class Posting(Base):
    """One job after normalizing and dedupe, shared across profiles (R3).

    ``fingerprint`` identifies the job across sources (company, normalized title and
    location, computed in JOB-32). ``status`` is new, updated, reposted or closed
    (JOB-33); ``closed_at`` is when it was closed, for retention (JOB-34).
    """

    __tablename__ = "posting"
    __table_args__ = (
        CheckConstraint(_in("status", POSTING_STATUSES), name="status"),
        CheckConstraint(_in("work_mode", WORK_MODES), name="work_mode"),
        CheckConstraint(
            "experience_min IS NULL OR experience_max IS NULL OR experience_min <= experience_max",
            name="experience_range",
        ),
        Index("ix_posting_status_last_seen_at", "status", "last_seen_at"),
        Index("ix_posting_company_id", "company_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    company_id: Mapped[int | None] = mapped_column(ForeignKey("company.id", ondelete="SET NULL"))
    company_name: Mapped[str] = mapped_column(String(200))
    title: Mapped[str] = mapped_column(Text)
    locations: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list, server_default="{}")
    work_mode: Mapped[str] = mapped_column(String(16), default="unknown", server_default="unknown")
    experience_min: Mapped[float | None] = mapped_column(Numeric(4, 1, asdecimal=False))
    experience_max: Mapped[float | None] = mapped_column(Numeric(4, 1, asdecimal=False))
    skills: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list, server_default="{}")
    description_html: Mapped[str | None] = mapped_column(Text)
    description_text: Mapped[str | None] = mapped_column(Text)
    apply_url: Mapped[str] = mapped_column(Text)
    posted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(16), default="new", server_default="new")
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    sources: Mapped[list[PostingSource]] = relationship(
        back_populates="posting", cascade="all, delete-orphan", passive_deletes=True
    )


class JobSkill(Base):
    """A skill a job can be searched by (JOB-83), from ``jobops.postings.job_skills``.

    ``posting.skills`` is for scores; this also has the tools only the search knows.
    """

    __tablename__ = "job_skills"
    __table_args__ = (Index("ix_job_skills_skill", "skill"),)

    job_id: Mapped[int] = mapped_column(
        ForeignKey("posting.id", ondelete="CASCADE"), primary_key=True
    )
    skill: Mapped[str] = mapped_column(Text, primary_key=True)


class PostingSource(Base):
    """Where a posting was seen: one row per source listing (R3.2).

    A job listed on Greenhouse and found again through Adzuna has one ``posting`` and
    two ``posting_source`` rows. ``added_by`` is who added it by hand, or whose inbox it came
    from: only they see it.
    """

    __tablename__ = "posting_source"
    __table_args__ = (
        UniqueConstraint("source", "external_id", name="uq_posting_source_source_external_id"),
        CheckConstraint(
            f"({_in('source', PERSONAL_SOURCES)}) = (added_by IS NOT NULL)", name="added_by"
        ),
        Index("ix_posting_source_posting_id", "posting_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    posting_id: Mapped[int] = mapped_column(ForeignKey("posting.id", ondelete="CASCADE"))
    source: Mapped[str] = mapped_column(String(32))
    external_id: Mapped[str] = mapped_column(String(200))
    url: Mapped[str] = mapped_column(Text)
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id", ondelete="SET NULL"))
    added_by: Mapped[int | None] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"))
    #: Runs in a row whose source answered for this company without this listing.
    missed_runs: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")

    posting: Mapped[Posting] = relationship(back_populates="sources")


ENTRY_KINDS = ("role", "project", "bullet", "skill")


class Profile(Base):
    """One job seeker's targets and weights (JOB-36). Loaded from ``profiles/<id>.yaml``, or
    made on the web by a person who has no file (JOB-126): ``source_file`` is ``web`` then.

    ``slug`` is the file's ``profile.id``. Every per-profile table points here.
    """

    __tablename__ = "profile"
    __table_args__ = (
        Index("ix_profile_user_id", "user_id"),
        CheckConstraint("weekly_goal BETWEEN 1 AND 99", name="weekly_goal"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"))
    slug: Mapped[str] = mapped_column(String(64), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    target_roles: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    experience_min: Mapped[float] = mapped_column(Numeric(4, 1, asdecimal=False))
    experience_max: Mapped[float] = mapped_column(Numeric(4, 1, asdecimal=False))
    #: [{"city": "Hyderabad", "work_modes": ["remote", "hybrid", "onsite"]}, ...]
    locations: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list)
    hard_filters: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list)
    visa_sponsorship_needed: Mapped[bool] = mapped_column(Boolean, default=False)
    #: {"role_fit": 30, "skills": 30, "experience": 20, "location": 15, "freshness": 5}
    weights: Mapped[dict[str, int]] = mapped_column(JSONB, default=dict)
    resume_path: Mapped[str | None] = mapped_column(Text)
    #: Contact details and education, only for resume PDFs: never sent to a model.
    resume: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    #: Applications to send in a week, set on the tracker page and never in the file (JOB-137).
    weekly_goal: Mapped[int | None] = mapped_column(SmallInteger)
    source_file: Mapped[str] = mapped_column(Text)
    content_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    entries: Mapped[list[ExperienceEntry]] = relationship(
        back_populates="profile", cascade="all, delete-orphan", passive_deletes=True
    )


class ExperienceEntry(Base):
    """One experience-bank item with its stable id (JOB-36).

    Roles, projects, bullets and skills are flattened into one table; a bullet's
    ``parent_entry_id`` is its role or project. ``details`` keeps the remaining fields
    (company, dates, skill level, url). Tailored lines must cite ``entry_id`` (R9).
    """

    __tablename__ = "experience_entry"
    __table_args__ = (
        CheckConstraint(_in("kind", ENTRY_KINDS), name="kind"),
        UniqueConstraint("profile_id", "entry_id", name="uq_experience_entry_profile_id_entry_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("profile.id", ondelete="CASCADE"))
    entry_id: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(16))
    parent_entry_id: Mapped[str | None] = mapped_column(String(100))
    text: Mapped[str] = mapped_column(Text)
    skills: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list, server_default="{}")
    metric: Mapped[str | None] = mapped_column(Text)
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    profile: Mapped[Profile] = relationship(back_populates="entries")


class Prescore(Base):
    """Rule-based score of one posting for one profile (R4, JOB-38).

    ``total`` is 0-100, the sum of the five dimension points. ``inputs_sha256`` covers
    everything the score was computed from (posting fields, the profile file, the rules
    version), so a posting is re-scored only when one of them changes, or when the score
    is a day old (freshness moves with time).
    """

    __tablename__ = "prescore"
    __table_args__ = (
        UniqueConstraint("posting_id", "profile_id", name="uq_prescore_posting_id_profile_id"),
        Index("ix_prescore_profile_id_total", "profile_id", "total"),
        CheckConstraint("total BETWEEN 0 AND 100", name="total"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    posting_id: Mapped[int] = mapped_column(ForeignKey("posting.id", ondelete="CASCADE"))
    profile_id: Mapped[int] = mapped_column(ForeignKey("profile.id", ondelete="CASCADE"))
    total: Mapped[float] = mapped_column(Numeric(4, 1, asdecimal=False))
    role_fit: Mapped[float] = mapped_column(Numeric(4, 1, asdecimal=False))
    skills: Mapped[float] = mapped_column(Numeric(4, 1, asdecimal=False))
    experience: Mapped[float] = mapped_column(Numeric(4, 1, asdecimal=False))
    location: Mapped[float] = mapped_column(Numeric(4, 1, asdecimal=False))
    freshness: Mapped[float] = mapped_column(Numeric(4, 1, asdecimal=False))
    matched_skills: Mapped[list[str]] = mapped_column(
        ARRAY(Text), default=list, server_default="{}"
    )
    missing_skills: Mapped[list[str]] = mapped_column(
        ARRAY(Text), default=list, server_default="{}"
    )
    #: Per dimension: fraction (0-1) and a short reason, plus the weights used.
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    rules_version: Mapped[int] = mapped_column(SmallInteger)
    inputs_sha256: Mapped[str] = mapped_column(String(64))
    scored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentScore(Base):
    """A model's score of one posting for one profile, with its reasons (R5, JOB-43).

    Same scale and dimensions as ``prescore``. ``details`` holds each dimension's rating
    (0-100) and note. A new score replaces the old one; ``inputs_sha256`` tells whether the
    posting or the profile changed since (``jobops.scoring.agent``).
    """

    __tablename__ = "agent_score"
    __table_args__ = (
        UniqueConstraint("posting_id", "profile_id", name="uq_agent_score_posting_id_profile_id"),
        Index("ix_agent_score_profile_id_total", "profile_id", "total"),
        CheckConstraint("total BETWEEN 0 AND 100", name="total"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    posting_id: Mapped[int] = mapped_column(ForeignKey("posting.id", ondelete="CASCADE"))
    profile_id: Mapped[int] = mapped_column(ForeignKey("profile.id", ondelete="CASCADE"))
    total: Mapped[float] = mapped_column(Numeric(4, 1, asdecimal=False))
    role_fit: Mapped[float] = mapped_column(Numeric(4, 1, asdecimal=False))
    skills: Mapped[float] = mapped_column(Numeric(4, 1, asdecimal=False))
    experience: Mapped[float] = mapped_column(Numeric(4, 1, asdecimal=False))
    location: Mapped[float] = mapped_column(Numeric(4, 1, asdecimal=False))
    freshness: Mapped[float] = mapped_column(Numeric(4, 1, asdecimal=False))
    why: Mapped[str] = mapped_column(Text)
    matched_skills: Mapped[list[str]] = mapped_column(
        ARRAY(Text), default=list, server_default="{}"
    )
    missing_skills: Mapped[list[str]] = mapped_column(
        ARRAY(Text), default=list, server_default="{}"
    )
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    agent: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    inputs_sha256: Mapped[str] = mapped_column(String(64))
    scored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


APPLICATION_STATES = ("saved", "applied", "interviewing", "offer", "rejected", "withdrawn")


class Application(Base):
    """One posting in a profile's tracker, with its current stage (R8, JOB-47).

    The posting cannot be deleted while it is tracked. ``changed_at`` is when the current
    stage was reached.
    """

    __tablename__ = "application"
    __table_args__ = (
        UniqueConstraint("profile_id", "posting_id", name="uq_application_profile_id_posting_id"),
        CheckConstraint(_in("state", APPLICATION_STATES), name="state"),
        Index("ix_application_posting_id", "posting_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("profile.id", ondelete="CASCADE"))
    posting_id: Mapped[int] = mapped_column(ForeignKey("posting.id", ondelete="RESTRICT"))
    state: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    #: When the person last asked the company about it (JOB-139).
    followed_up_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApplicationEvent(Base):
    """One change of an application's stage (R8.1, JOB-49).

    ``from_state`` is empty for the first event, when the job entered the tracker.
    Written only by ``jobops.tracker``, together with ``application.state``.
    """

    __tablename__ = "application_event"
    __table_args__ = (
        CheckConstraint(_in("from_state", APPLICATION_STATES), name="from_state"),
        CheckConstraint(_in("to_state", APPLICATION_STATES), name="to_state"),
        Index("ix_application_event_application_id", "application_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    application_id: Mapped[int] = mapped_column(ForeignKey("application.id", ondelete="CASCADE"))
    from_state: Mapped[str | None] = mapped_column(String(16))
    to_state: Mapped[str] = mapped_column(String(16))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    #: The company's email the person accepted this change from (JOB-120).
    job_email_id: Mapped[int | None] = mapped_column(
        ForeignKey("job_email.id", ondelete="SET NULL")
    )


class JobNote(Base):
    """A person's own note on one posting (JOB-76). It keeps the posting from being deleted."""

    __tablename__ = "job_note"
    __table_args__ = (
        UniqueConstraint("profile_id", "posting_id", name="uq_job_note_profile_id_posting_id"),
        Index("ix_job_note_posting_id", "posting_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("profile.id", ondelete="CASCADE"))
    posting_id: Mapped[int] = mapped_column(ForeignKey("posting.id", ondelete="RESTRICT"))
    text: Mapped[str] = mapped_column(Text)
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


JOB_EMAIL_KINDS = (
    "received",
    "interview",
    "assessment",
    "rejection",
    "offer",
    "unclear",
    "other",  # not about an application (JOB-149); its sender and subject are not kept
)


class JobEmail(Base):
    """One message in the job mailbox, stored once (JOB-117). Never its text.

    ``mailbox``, ``uid_validity`` and ``uid`` say where it was last seen, so that the next
    check goes on from there. ``sender`` and ``subject`` were written by a stranger.
    """

    __tablename__ = "job_email"
    __table_args__ = (
        CheckConstraint(_in("kind", JOB_EMAIL_KINDS), name="kind"),
        UniqueConstraint("user_id", "message_id", name="uq_job_email_user_id_message_id"),
        Index("ix_job_email_mailbox", "mailbox", "uid_validity", "uid"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    #: Whose mailbox it came to
    user_id: Mapped[int] = mapped_column(ForeignKey("app_user.id", ondelete="CASCADE"))
    mailbox: Mapped[str] = mapped_column(Text)
    uid_validity: Mapped[int] = mapped_column(BigInteger)
    uid: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[str] = mapped_column(Text)
    sender: Mapped[str] = mapped_column(Text)
    subject: Mapped[str] = mapped_column(Text)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    recorded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    matched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    kind: Mapped[str | None] = mapped_column(String(16))
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class JobEmailCandidate(Base):
    """An application a job email can be about (JOB-118).

    One row for an email is a match, several are a choice for the person, and none, once
    ``job_email.matched_at`` is set, means that it matched nothing.
    """

    __tablename__ = "job_email_candidate"
    __table_args__ = (Index("ix_job_email_candidate_application_id", "application_id"),)

    job_email_id: Mapped[int] = mapped_column(
        ForeignKey("job_email.id", ondelete="CASCADE"), primary_key=True
    )
    application_id: Mapped[int] = mapped_column(
        ForeignKey("application.id", ondelete="CASCADE"), primary_key=True
    )


class TailoredOutput(Base):
    """Resume content tailored to one posting for one profile (R9, JOB-51).

    ``content`` holds every line with the bank ids it came from, as ``jobops.tailoring``
    checked it, and ``bank_ids`` all ids used. The PDF is made from it on request. The
    posting cannot be deleted while it has one.
    """

    __tablename__ = "tailored_output"
    __table_args__ = (
        UniqueConstraint(
            "profile_id", "posting_id", name="uq_tailored_output_profile_id_posting_id"
        ),
        Index("ix_tailored_output_posting_id", "posting_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("profile.id", ondelete="CASCADE"))
    posting_id: Mapped[int] = mapped_column(ForeignKey("posting.id", ondelete="RESTRICT"))
    content: Mapped[dict[str, Any]] = mapped_column(JSONB)
    bank_ids: Mapped[list[str]] = mapped_column(ARRAY(Text))
    agent: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BaseResume(Base):
    """A person's base resume for one role, as text read from their .docx (JOB-71).

    Read by ``make profiles`` on the person's computer, where the file is; the app never
    sees the file. ``content_sha256`` is the .docx's digest.
    """

    __tablename__ = "base_resume"
    __table_args__ = (
        UniqueConstraint("profile_id", "role", name="uq_base_resume_profile_id_role"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("profile.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    source_file: Mapped[str] = mapped_column(Text)
    content_sha256: Mapped[str] = mapped_column(String(64))
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class RoleResume(Base):
    """A resume tailored to one posting with a role's prompt pack (JOB-71).

    ``resume`` is the checked ``resume`` object of the model's answer, with the locked facts
    put back; ``extras`` the rest (match report, warnings, questions, change log) plus
    ``restored``, the fields JobOps put back. ``status`` is the model's: ``error`` means it
    made no resume. One per posting and profile; tailoring again replaces it.
    """

    __tablename__ = "role_resume"
    __table_args__ = (
        UniqueConstraint("profile_id", "posting_id", name="uq_role_resume_profile_id_posting_id"),
        Index("ix_role_resume_posting_id", "posting_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("profile.id", ondelete="CASCADE"))
    posting_id: Mapped[int] = mapped_column(ForeignKey("posting.id", ondelete="RESTRICT"))
    role: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    resume: Mapped[dict[str, Any]] = mapped_column(JSONB)
    extras: Mapped[dict[str, Any]] = mapped_column(JSONB)
    pages: Mapped[int | None] = mapped_column(Integer)
    #: The country whose format it has; empty when it was made before JOB-141
    region: Mapped[str | None] = mapped_column(String(20))
    agent: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


TAILOR_STATES = ("waiting", "working", "done", "failed")


class TailorRequest(Base):
    """A click on "Tailor resume" (JOB-79, ADR 0009). One per posting and profile.

    The web app writes ``waiting``; the helper on the person's computer takes it from there.
    ``problem`` says why it failed. It does not keep a posting from being deleted: the
    resume it led to does.
    """

    __tablename__ = "tailor_request"
    __table_args__ = (
        UniqueConstraint(
            "profile_id", "posting_id", name="uq_tailor_request_profile_id_posting_id"
        ),
        Index("ix_tailor_request_posting_id", "posting_id"),
        CheckConstraint(_in("state", TAILOR_STATES), name="state"),
        CheckConstraint("pages IN (1, 2)", name="pages"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("profile.id", ondelete="CASCADE"))
    posting_id: Mapped[int] = mapped_column(ForeignKey("posting.id", ondelete="CASCADE"))
    role: Mapped[str] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(16))
    problem: Mapped[str | None] = mapped_column(Text)
    #: The country the person was looking at; empty when they chose none
    region: Mapped[str | None] = mapped_column(String(20))
    #: The length they picked; empty for the one in their profile
    pages: Mapped[int | None] = mapped_column(Integer)
    requested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


CHAT_DECISIONS = ("applied", "discarded", "replaced")


class ChatTurn(Base):
    """One message in the chat about a tailored resume, with its answer (JOB-143, ADR 0020).

    ``proposal`` is the whole changed resume and ``changes`` what differs, for the person to
    read. It is only a proposal: the resume changes when ``decision`` becomes ``applied``.
    ``based_on`` is when the resume it started from was made.
    """

    __tablename__ = "chat_turn"
    __table_args__ = (
        Index("ix_chat_turn_profile_id_posting_id", "profile_id", "posting_id"),
        Index("ix_chat_turn_posting_id", "posting_id"),
        # One message at a time for each job
        Index(
            "uq_chat_turn_active",
            "profile_id",
            "posting_id",
            unique=True,
            postgresql_where=text("state IN ('waiting', 'working')"),
        ),
        CheckConstraint(_in("state", TAILOR_STATES), name="state"),
        CheckConstraint(_in("decision", CHAT_DECISIONS), name="decision"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("profile.id", ondelete="CASCADE"))
    posting_id: Mapped[int] = mapped_column(ForeignKey("posting.id", ondelete="CASCADE"))
    asked: Mapped[str] = mapped_column(Text)
    asked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    state: Mapped[str] = mapped_column(String(16))
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    problem: Mapped[str | None] = mapped_column(Text)
    answer: Mapped[str | None] = mapped_column(Text)
    proposal: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    changes: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")
    based_on: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision: Mapped[str | None] = mapped_column(String(16))


EVAL_LABELS = ("good", "maybe", "bad")


class EvalLabel(Base):
    """A person's verdict on one posting for one profile (R11, JOB-39).

    ``snapshot`` keeps the posting fields the pre-score reads, as they were when it was
    labelled, so the eval set survives the posting being closed or deleted and always
    scores the same input. ``fingerprint`` identifies the posting across that, and
    relabelling a posting replaces the label. A label also protects its posting from
    retention, like any table that points at ``posting``.
    """

    __tablename__ = "eval_label"
    __table_args__ = (
        UniqueConstraint("profile_id", "fingerprint", name="uq_eval_label_profile_id_fingerprint"),
        CheckConstraint(_in("label", EVAL_LABELS), name="label"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("profile.id", ondelete="CASCADE"))
    posting_id: Mapped[int | None] = mapped_column(ForeignKey("posting.id", ondelete="SET NULL"))
    fingerprint: Mapped[str] = mapped_column(String(64))
    label: Mapped[str] = mapped_column(String(8))
    note: Mapped[str | None] = mapped_column(Text)
    snapshot: Mapped[dict[str, Any]] = mapped_column(JSONB)
    labelled_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class EvalResult(Base):
    """How well the pre-score ranks one profile's labelled postings, at one point in time
    (JOB-39). One row per evaluation, so the history shows whether changes helped."""

    __tablename__ = "eval_result"
    __table_args__ = (
        Index("ix_eval_result_profile_id_evaluated_at", "profile_id", "evaluated_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("profile.id", ondelete="CASCADE"))
    run_id: Mapped[int | None] = mapped_column(ForeignKey("run.id", ondelete="SET NULL"))
    labelled: Mapped[int] = mapped_column(Integer)
    good: Mapped[int] = mapped_column(Integer)
    maybe: Mapped[int] = mapped_column(Integer)
    bad: Mapped[int] = mapped_column(Integer)
    #: Gain of the top 10 (good 1, maybe 0.5) over min(10, labelled).
    precision_at_10: Mapped[float] = mapped_column(Numeric(4, 3, asdecimal=False))
    #: Good postings ranked in the bottom half: fits the rules miss.
    good_in_bottom_half: Mapped[int] = mapped_column(Integer)
    rules_version: Mapped[int] = mapped_column(SmallInteger)
    weights: Mapped[dict[str, int]] = mapped_column(JSONB)
    #: The top 10 and the worst misses, for the report.
    details: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    evaluated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


#: pending: not probed yet. proposed: a board lists one of its Adzuna titles.
#: unconfirmed: a board answered under a guessed slug but lists none of its titles.
#: not_found: no supported board answered. rejected: you said no. added: now in the
#: watchlist.
DISCOVERY_STATUSES = ("pending", "proposed", "unconfirmed", "not_found", "rejected", "added")


class DiscoveredCompany(Base):
    """An employer seen on Adzuna that is not in the watchlist (JOB-28).

    Only a proposal: nothing here is ever copied into ``company`` automatically.
    """

    __tablename__ = "discovered_company"
    __table_args__ = (CheckConstraint(_in("status", DISCOVERY_STATUSES), name="status"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    #: ``normalize_company(name)``, so "Example Corp Pvt Ltd" and "Example" are one row.
    name_key: Mapped[str] = mapped_column(String(200), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    ats: Mapped[str | None] = mapped_column(String(32))
    board_slug: Mapped[str | None] = mapped_column(String(200))
    #: Open jobs on the detected board, and how many of its Adzuna titles are among them.
    board_jobs: Mapped[int | None] = mapped_column(Integer)
    matched_titles: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    #: Open Adzuna postings for this employer, and up to 20 of their titles.
    adzuna_postings: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    titles: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list, server_default="{}")
    #: Boards tried in the last check, as "ats:slug".
    tried: Mapped[list[str]] = mapped_column(ARRAY(Text), default=list, server_default="{}")
    first_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    last_seen_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


INBOX_FITS = ("in_band", "stretch", "flagged", "second_tier")
INBOX_STATUSES = ("live", "closed", "unverified")
INBOX_SPONSORSHIPS = ("unstated", "barred", "citizenship_or_clearance", "other")
INBOX_RESULTS = ("imported", "rejected")


class InboxRole(Base):
    """What the board check says about a job, for one profile (JOB-150).

    ``company_key`` is the normalized company. With ``req_id``, or else ``official_url``, it
    identifies the role across files. Written only by ``jobops.inbox``; the person may read it.
    """

    __tablename__ = "inbox_role"
    __table_args__ = (
        UniqueConstraint(
            "profile_id", "company_key", "req_id", name="uq_inbox_role_profile_id_company_req"
        ),
        CheckConstraint(_in("fit", INBOX_FITS), name="fit"),
        CheckConstraint(_in("status", INBOX_STATUSES), name="status"),
        CheckConstraint(_in("sponsorship", INBOX_SPONSORSHIPS), name="sponsorship"),
        Index("ix_inbox_role_posting_id", "posting_id"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    profile_id: Mapped[int] = mapped_column(ForeignKey("profile.id", ondelete="CASCADE"))
    posting_id: Mapped[int] = mapped_column(ForeignKey("posting.id", ondelete="CASCADE"))
    company_key: Mapped[str] = mapped_column(String(200))
    req_id: Mapped[str | None] = mapped_column(String(200))
    official_url: Mapped[str] = mapped_column(Text)
    title: Mapped[str] = mapped_column(Text)
    fit: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(16))
    sponsorship: Mapped[str] = mapped_column(String(32))
    rank: Mapped[int | None] = mapped_column(Integer)
    why: Mapped[str] = mapped_column(Text)
    notes: Mapped[str] = mapped_column(Text)
    #: {"min", "max", "currency", "period", "note"}, only when the company published it
    salary: Mapped[dict[str, Any] | None] = mapped_column(JSONB(none_as_null=True))
    experience_note: Mapped[str | None] = mapped_column(Text)
    first_seen: Mapped[date | None] = mapped_column(Date)
    last_verified: Mapped[date] = mapped_column(Date)
    deadline: Mapped[date | None] = mapped_column(Date)
    #: When the newest file that named it was made. An older file does not change it.
    reported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    #: When an import put it in the tracker as saved. Imports stopped doing that (JOB-158).
    saved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class LinkCheck(Base):
    """What the own page of a job on no board says about it (JOB-166, ``jobops.links``)."""

    __tablename__ = "link_check"
    __table_args__ = (
        CheckConstraint(_in("result", LINK_RESULTS), name="result"),
        CheckConstraint("person IN ('closed', 'open')", name="person"),
    )

    posting_id: Mapped[int] = mapped_column(
        ForeignKey("posting.id", ondelete="CASCADE"), primary_key=True, autoincrement=False
    )
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    result: Mapped[str | None] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(Text)
    #: Checks in a row that found the page gone
    gone: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    #: This check or a person closed the job, so the inbox does not open it again
    closed: Mapped[bool] = mapped_column(default=False, server_default=false())
    #: What a person said instead: "closed" or "open". The page is not asked then.
    person: Mapped[str | None] = mapped_column(String(16))


class BackupRun(Base):
    """A backup that worked, or the ``problem`` of one that did not (JOB-169)."""

    __tablename__ = "backup_run"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    problem: Mapped[str | None] = mapped_column(Text)


class InboxRun(Base):
    """One file of the inbox that was dealt with, and what it changed (JOB-150).

    A rejected file keeps its ``problem`` and is not read again unless someone asks for it.
    """

    __tablename__ = "inbox_run"
    __table_args__ = (
        UniqueConstraint("path", name="uq_inbox_run_path"),
        UniqueConstraint("run_id", name="uq_inbox_run_run_id"),
        CheckConstraint(_in("result", INBOX_RESULTS), name="result"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    path: Mapped[str] = mapped_column(Text)
    #: From the file. Empty when it was rejected.
    run_id: Mapped[str | None] = mapped_column(String(100))
    result: Mapped[str] = mapped_column(String(16))
    problem: Mapped[str | None] = mapped_column(Text)
    received: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    inserted: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    updated: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    closed: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    skipped: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
