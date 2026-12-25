"""People can make their own profile on the web (JOB-126).

``onboarding.draft`` keeps what they typed so far. The role ``jobops_person`` may now write
profiles, banks and base resumes: only a person's own, as the policies of 0024 say for
reading and writing alike.

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-25 22:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0029"
down_revision: str | None = "0028"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLE = "jobops_person"
RIGHTS = {
    "profile": "INSERT, UPDATE",
    "experience_entry": "INSERT, UPDATE, DELETE",
    "base_resume": "INSERT, UPDATE",
}


def upgrade() -> None:
    op.add_column(
        "onboarding",
        sa.Column("draft", postgresql.JSONB(astext_type=sa.Text(), none_as_null=True)),
    )
    for table, rights in RIGHTS.items():
        op.execute(f"GRANT {rights} ON {table} TO {ROLE}")
        op.execute(f"GRANT USAGE ON SEQUENCE {table}_id_seq TO {ROLE}")


def downgrade() -> None:
    for table, rights in RIGHTS.items():
        op.execute(f"REVOKE USAGE ON SEQUENCE {table}_id_seq FROM {ROLE}")
        op.execute(f"REVOKE {rights} ON {table} FROM {ROLE}")
    op.drop_column("onboarding", "draft")
