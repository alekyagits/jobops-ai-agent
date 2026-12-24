"""Messages read from the job mailbox: job_email (JOB-117).

Revision ID: 0019
Revises: 0018
Create Date: 2026-12-24 19:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019"
down_revision: str | None = "0018"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "job_email",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("mailbox", sa.Text(), nullable=False),
        sa.Column("uid_validity", sa.BigInteger(), nullable=False),
        sa.Column("uid", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.Text(), nullable=False),
        sa.Column("sender", sa.Text(), nullable=False),
        sa.Column("subject", sa.Text(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "recorded_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_job_email")),
        sa.UniqueConstraint("message_id", name=op.f("uq_job_email_message_id")),
    )
    op.create_index("ix_job_email_mailbox", "job_email", ["mailbox", "uid_validity", "uid"])


def downgrade() -> None:
    op.drop_index("ix_job_email_mailbox", table_name="job_email")
    op.drop_table("job_email")
