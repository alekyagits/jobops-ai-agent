"""The person's answer to a job email, and changes that came from one (JOB-120).

Revision ID: 0022
Revises: 0021
Create Date: 2026-12-24 21:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0022"
down_revision: str | None = "0021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("job_email", sa.Column("answered_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("application_event", sa.Column("job_email_id", sa.BigInteger(), nullable=True))
    op.create_foreign_key(
        op.f("fk_application_event_job_email_id_job_email"),
        "application_event",
        "job_email",
        ["job_email_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_constraint(
        op.f("fk_application_event_job_email_id_job_email"), "application_event", type_="foreignkey"
    )
    op.drop_column("application_event", "job_email_id")
    op.drop_column("job_email", "answered_at")
