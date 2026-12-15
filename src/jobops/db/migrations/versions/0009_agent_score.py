"""Model scores per posting and profile: agent_score (JOB-43).

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-15 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "agent_score",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("posting_id", sa.BigInteger(), nullable=False),
        sa.Column("profile_id", sa.Integer(), nullable=False),
        sa.Column("total", sa.Numeric(precision=4, scale=1, asdecimal=False), nullable=False),
        sa.Column("role_fit", sa.Numeric(precision=4, scale=1, asdecimal=False), nullable=False),
        sa.Column("skills", sa.Numeric(precision=4, scale=1, asdecimal=False), nullable=False),
        sa.Column("experience", sa.Numeric(precision=4, scale=1, asdecimal=False), nullable=False),
        sa.Column("location", sa.Numeric(precision=4, scale=1, asdecimal=False), nullable=False),
        sa.Column("freshness", sa.Numeric(precision=4, scale=1, asdecimal=False), nullable=False),
        sa.Column("why", sa.Text(), nullable=False),
        sa.Column(
            "matched_skills", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False
        ),
        sa.Column(
            "missing_skills", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False
        ),
        sa.Column(
            "details", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False
        ),
        sa.Column("agent", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("inputs_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "scored_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint("total BETWEEN 0 AND 100", name=op.f("ck_agent_score_total")),
        sa.ForeignKeyConstraint(
            ["posting_id"],
            ["posting.id"],
            name=op.f("fk_agent_score_posting_id_posting"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["profile_id"],
            ["profile.id"],
            name=op.f("fk_agent_score_profile_id_profile"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_agent_score")),
        sa.UniqueConstraint(
            "posting_id", "profile_id", name="uq_agent_score_posting_id_profile_id"
        ),
    )
    op.create_index(
        "ix_agent_score_profile_id_total", "agent_score", ["profile_id", "total"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_agent_score_profile_id_total", table_name="agent_score")
    op.drop_table("agent_score")
