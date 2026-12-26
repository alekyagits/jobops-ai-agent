"""How many applications a person wants to send in a week (JOB-137).

Empty until they set a goal. The role ``jobops_person`` may already update its own profile.

Revision ID: 0033
Revises: 0032
Create Date: 2026-12-26 20:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0033"
down_revision: str | None = "0032"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("profile", sa.Column("weekly_goal", sa.SmallInteger(), nullable=True))
    op.create_check_constraint(
        op.f("ck_profile_weekly_goal"), "profile", "weekly_goal BETWEEN 1 AND 99"
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_profile_weekly_goal"), "profile", type_="check")
    op.drop_column("profile", "weekly_goal")
