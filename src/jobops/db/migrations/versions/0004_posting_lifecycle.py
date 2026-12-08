"""Posting lifecycle: missed runs per listing, closed time per posting (JOB-33).

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-08 15:10:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "posting_source",
        sa.Column("missed_runs", sa.SmallInteger(), server_default="0", nullable=False),
    )
    op.add_column("posting", sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("posting", "closed_at")
    op.drop_column("posting_source", "missed_runs")
