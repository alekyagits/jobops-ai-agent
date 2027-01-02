"""What the own pages of jobs on no board say about them: link_check (JOB-166).

It is the system's, like ``inbox_run``: the role ``jobops_person`` gets no rights on it.

Revision ID: 0043
Revises: 0042
Create Date: 2027-01-02 08:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0043"
down_revision: str | None = "0042"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "link_check",
        sa.Column("posting_id", sa.BigInteger(), autoincrement=False, nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.Column("result", sa.String(length=16)),
        sa.Column("reason", sa.Text()),
        sa.Column("gone", sa.Integer(), server_default="0", nullable=False),
        sa.Column("closed", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("person", sa.String(length=16)),
        sa.CheckConstraint(
            "result IN ('open', 'closed', 'gone', 'unknown')", name=op.f("ck_link_check_result")
        ),
        sa.CheckConstraint("person IN ('closed', 'open')", name=op.f("ck_link_check_person")),
        sa.ForeignKeyConstraint(
            ["posting_id"],
            ["posting.id"],
            name=op.f("fk_link_check_posting_id_posting"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("posting_id", name=op.f("pk_link_check")),
    )


def downgrade() -> None:
    """Jobs that were closed stay closed."""
    op.drop_table("link_check")
