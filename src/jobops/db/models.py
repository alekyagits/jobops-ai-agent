"""Shared ingestion tables: company, run, raw_fetch.

Status-like columns are plain strings guarded by CHECK constraints rather than Postgres
enums, so adding a value later is a one-line migration.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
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
    func,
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
    "unknown",
)
RUN_STATUSES = ("running", "succeeded", "partial", "failed")
RUN_TRIGGERS = ("scheduled", "catch_up", "manual")
POSTING_STATUSES = ("new", "updated", "reposted", "closed")
WORK_MODES = ("onsite", "hybrid", "remote", "unknown")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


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

    Rows older than 14 days are deleted by the retention job.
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


class PostingSource(Base):
    """Where a posting was seen: one row per source listing (R3.2).

    A job listed on Greenhouse and found again through Adzuna has one ``posting`` and
    two ``posting_source`` rows.
    """

    __tablename__ = "posting_source"
    __table_args__ = (
        UniqueConstraint("source", "external_id", name="uq_posting_source_source_external_id"),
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
    #: Runs in a row whose source answered for this company without this listing.
    missed_runs: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")

    posting: Mapped[Posting] = relationship(back_populates="sources")
