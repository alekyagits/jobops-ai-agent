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
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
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
