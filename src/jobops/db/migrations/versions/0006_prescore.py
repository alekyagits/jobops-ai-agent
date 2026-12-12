"""Pre-score per posting and profile: prescore (JOB-38).

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-12 14:59:23.183159
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "prescore",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("posting_id", sa.BigInteger(), nullable=False),
        sa.Column("profile_id", sa.Integer(), nullable=False),
        sa.Column("total", sa.Numeric(precision=4, scale=1, asdecimal=False), nullable=False),
        sa.Column("role_fit", sa.Numeric(precision=4, scale=1, asdecimal=False), nullable=False),
        sa.Column("skills", sa.Numeric(precision=4, scale=1, asdecimal=False), nullable=False),
        sa.Column("experience", sa.Numeric(precision=4, scale=1, asdecimal=False), nullable=False),
        sa.Column("location", sa.Numeric(precision=4, scale=1, asdecimal=False), nullable=False),
        sa.Column("freshness", sa.Numeric(precision=4, scale=1, asdecimal=False), nullable=False),
        sa.Column(
            "matched_skills", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False
        ),
        sa.Column(
            "missing_skills", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False
        ),
        sa.Column(
            "details", postgresql.JSONB(astext_type=sa.Text()), server_default="{}", nullable=False
        ),
        sa.Column("rules_version", sa.SmallInteger(), nullable=False),
        sa.Column("inputs_sha256", sa.String(length=64), nullable=False),
        sa.Column(
            "scored_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint("total BETWEEN 0 AND 100", name=op.f("ck_prescore_total")),
        sa.ForeignKeyConstraint(
            ["posting_id"],
            ["posting.id"],
            name=op.f("fk_prescore_posting_id_posting"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["profile_id"],
            ["profile.id"],
            name=op.f("fk_prescore_profile_id_profile"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_prescore")),
        sa.UniqueConstraint("posting_id", "profile_id", name="uq_prescore_posting_id_profile_id"),
    )
    op.create_index(
        "ix_prescore_profile_id_total", "prescore", ["profile_id", "total"], unique=False
    )


def downgrade() -> None:
    op.drop_index("ix_prescore_profile_id_total", table_name="prescore")
    op.drop_table("prescore")
