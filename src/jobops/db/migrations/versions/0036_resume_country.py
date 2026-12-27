"""The country whose format a role-tailored resume has (JOB-141).

``tailor_request`` holds the country the person was looking at when they asked, and
``role_resume`` the one the resume was made for. Empty for older rows: those follow the job's
country, as before.

Revision ID: 0036
Revises: 0035
Create Date: 2026-12-27 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0036"
down_revision: str | None = "0035"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    for table in ("tailor_request", "role_resume"):
        op.add_column(table, sa.Column("region", sa.String(20)))


def downgrade() -> None:
    for table in ("role_resume", "tailor_request"):
        op.drop_column(table, "region")
