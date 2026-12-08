"""Normalized postings: posting and posting_source (JOB-29).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-08 12:53:37.759378
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "posting",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("fingerprint", sa.String(length=64), nullable=False),
        sa.Column("company_id", sa.Integer(), nullable=True),
        sa.Column("company_name", sa.String(length=200), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("locations", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("work_mode", sa.String(length=16), server_default="unknown", nullable=False),
        sa.Column(
            "experience_min", sa.Numeric(precision=4, scale=1, asdecimal=False), nullable=True
        ),
        sa.Column(
            "experience_max", sa.Numeric(precision=4, scale=1, asdecimal=False), nullable=True
        ),
        sa.Column("skills", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("description_html", sa.Text(), nullable=True),
        sa.Column("description_text", sa.Text(), nullable=True),
        sa.Column("apply_url", sa.Text(), nullable=False),
        sa.Column("posted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("status", sa.String(length=16), server_default="new", nullable=False),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('new', 'updated', 'reposted', 'closed')", name=op.f("ck_posting_status")
        ),
        sa.CheckConstraint(
            "work_mode IN ('onsite', 'hybrid', 'remote', 'unknown')",
            name=op.f("ck_posting_work_mode"),
        ),
        sa.CheckConstraint(
            "experience_min IS NULL OR experience_max IS NULL OR experience_min <= experience_max",
            name=op.f("ck_posting_experience_range"),
        ),
        sa.ForeignKeyConstraint(
            ["company_id"],
            ["company.id"],
            name=op.f("fk_posting_company_id_company"),
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_posting")),
        sa.UniqueConstraint("fingerprint", name=op.f("uq_posting_fingerprint")),
    )
    op.create_index("ix_posting_company_id", "posting", ["company_id"], unique=False)
    op.create_index(
        "ix_posting_status_last_seen_at", "posting", ["status", "last_seen_at"], unique=False
    )
    op.create_table(
        "posting_source",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("posting_id", sa.BigInteger(), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column("external_id", sa.String(length=200), nullable=False),
        sa.Column("url", sa.Text(), nullable=False),
        sa.Column(
            "first_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "last_seen_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("last_run_id", sa.Integer(), nullable=True),
        sa.ForeignKeyConstraint(
            ["last_run_id"],
            ["run.id"],
            name=op.f("fk_posting_source_last_run_id_run"),
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["posting_id"],
            ["posting.id"],
            name=op.f("fk_posting_source_posting_id_posting"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_posting_source")),
        sa.UniqueConstraint("source", "external_id", name="uq_posting_source_source_external_id"),
    )
    op.create_index("ix_posting_source_posting_id", "posting_source", ["posting_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_posting_source_posting_id", table_name="posting_source")
    op.drop_table("posting_source")
    op.drop_index("ix_posting_status_last_seen_at", table_name="posting")
    op.drop_index("ix_posting_company_id", table_name="posting")
    op.drop_table("posting")
