"""Companies found on Adzuna, proposed for the watchlist: discovered_company (JOB-28).

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-13 11:54:03.636309
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "discovered_company",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name_key", sa.String(length=200), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("status", sa.String(length=16), server_default="pending", nullable=False),
        sa.Column("ats", sa.String(length=32), nullable=True),
        sa.Column("board_slug", sa.String(length=200), nullable=True),
        sa.Column("board_jobs", sa.Integer(), nullable=True),
        sa.Column("matched_titles", sa.Integer(), server_default="0", nullable=False),
        sa.Column("adzuna_postings", sa.Integer(), server_default="0", nullable=False),
        sa.Column("titles", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("tried", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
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
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('pending', 'proposed', 'unconfirmed', 'not_found', 'rejected', 'added')",
            name=op.f("ck_discovered_company_status"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_discovered_company")),
        sa.UniqueConstraint("name_key", name=op.f("uq_discovered_company_name_key")),
    )


def downgrade() -> None:
    op.drop_table("discovered_company")
