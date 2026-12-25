"""A new user's country, places and resume text, before they have a profile (JOB-103).

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-25 21:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0028"
down_revision: str | None = "0027"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLE = "jobops_person"
ME = "NULLIF(current_setting('jobops.user_id', true), '')::integer"


def upgrade() -> None:
    op.create_table(
        "onboarding",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("region", sa.String(length=32), nullable=False),
        sa.Column("locations", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("resume_text", sa.Text(), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["app_user.id"],
            name=op.f("fk_onboarding_user_id_app_user"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_onboarding")),
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON onboarding TO {ROLE}")
    op.execute("ALTER TABLE onboarding ENABLE ROW LEVEL SECURITY")
    op.execute(f"CREATE POLICY own_rows ON onboarding TO {ROLE} USING (user_id = {ME})")


def downgrade() -> None:
    op.drop_table("onboarding")
