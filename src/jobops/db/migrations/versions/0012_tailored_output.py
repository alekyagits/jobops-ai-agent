"""Tailored resume content: tailored_output (JOB-51).

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-16 21:45:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "tailored_output",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("profile_id", sa.Integer(), nullable=False),
        sa.Column("posting_id", sa.BigInteger(), nullable=False),
        sa.Column("content", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("bank_ids", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column("pdf_path", sa.Text(), nullable=True),
        sa.Column("agent", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["posting_id"],
            ["posting.id"],
            name=op.f("fk_tailored_output_posting_id_posting"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["profile_id"],
            ["profile.id"],
            name=op.f("fk_tailored_output_profile_id_profile"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_tailored_output")),
        sa.UniqueConstraint(
            "profile_id", "posting_id", name="uq_tailored_output_profile_id_posting_id"
        ),
    )
    op.create_index(
        "ix_tailored_output_posting_id", "tailored_output", ["posting_id"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_tailored_output_posting_id", table_name="tailored_output")
    op.drop_table("tailored_output")
