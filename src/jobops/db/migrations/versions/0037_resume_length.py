"""The length the person picked for a tailored resume (JOB-142).

Empty when they picked none: the length in their profile counts then.

Revision ID: 0037
Revises: 0036
Create Date: 2026-12-27 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0037"
down_revision: str | None = "0036"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("tailor_request", sa.Column("pages", sa.Integer()))
    op.create_check_constraint(op.f("ck_tailor_request_pages"), "tailor_request", "pages IN (1, 2)")


def downgrade() -> None:
    op.drop_constraint(op.f("ck_tailor_request_pages"), "tailor_request", type_="check")
    op.drop_column("tailor_request", "pages")
