"""What a job email means: job_email.kind (JOB-119).

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-24 21:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021"
down_revision: str | None = "0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("job_email", sa.Column("kind", sa.String(length=16), nullable=True))
    op.create_check_constraint(
        op.f("ck_job_email_kind"),
        "job_email",
        "kind IN ('received', 'interview', 'assessment', 'rejection', 'offer', 'unclear')",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_job_email_kind"), "job_email", type_="check")
    op.drop_column("job_email", "kind")
