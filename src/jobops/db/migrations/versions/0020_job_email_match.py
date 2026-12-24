"""The applications a job email can be about: job_email_candidate (JOB-118).

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-24 20:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020"
down_revision: str | None = "0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("job_email", sa.Column("matched_at", sa.DateTime(timezone=True), nullable=True))
    op.create_table(
        "job_email_candidate",
        sa.Column("job_email_id", sa.BigInteger(), nullable=False),
        sa.Column("application_id", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_email_id"],
            ["job_email.id"],
            name=op.f("fk_job_email_candidate_job_email_id_job_email"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["application_id"],
            ["application.id"],
            name=op.f("fk_job_email_candidate_application_id_application"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint(
            "job_email_id", "application_id", name=op.f("pk_job_email_candidate")
        ),
    )
    op.create_index(
        "ix_job_email_candidate_application_id", "job_email_candidate", ["application_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_job_email_candidate_application_id", table_name="job_email_candidate")
    op.drop_table("job_email_candidate")
    op.drop_column("job_email", "matched_at")
