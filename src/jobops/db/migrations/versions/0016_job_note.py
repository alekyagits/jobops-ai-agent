"""A person's own notes on a job: job_note (JOB-76).

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-19 14:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "job_note",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("profile_id", sa.Integer(), nullable=False),
        sa.Column("posting_id", sa.BigInteger(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column(
            "changed_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["posting_id"],
            ["posting.id"],
            name=op.f("fk_job_note_posting_id_posting"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["profile_id"],
            ["profile.id"],
            name=op.f("fk_job_note_profile_id_profile"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_note")),
        sa.UniqueConstraint("profile_id", "posting_id", name="uq_job_note_profile_id_posting_id"),
    )
    op.create_index("ix_job_note_posting_id", "job_note", ["posting_id"])


def downgrade() -> None:
    op.drop_index("ix_job_note_posting_id", table_name="job_note")
    op.drop_table("job_note")
