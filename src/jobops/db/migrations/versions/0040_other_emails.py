"""Emails that are not about an application, and a new look at the recent ones (JOB-149).

Revision ID: 0040
Revises: 0039
Create Date: 2026-12-29 10:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0040"
down_revision: str | None = "0039"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KINDS = ("received", "interview", "assessment", "rejection", "offer", "unclear")


def _allow(kinds: Sequence[str]) -> None:
    op.drop_constraint(op.f("ck_job_email_kind"), "job_email", type_="check")
    listed = ", ".join(f"'{kind}'" for kind in kinds)
    op.create_check_constraint(op.f("ck_job_email_kind"), "job_email", f"kind IN ({listed})")


def upgrade() -> None:
    _allow((*KINDS, "other"))
    # Without a kind, the next mailbox check sorts an email again. It reads 30 days back, so
    # older ones stay as they are, and so does one a person moved a job with.
    op.execute(
        "UPDATE job_email SET kind = NULL WHERE received_at > now() - interval '29 days' "
        "AND NOT EXISTS (SELECT FROM application_event e WHERE e.job_email_id = job_email.id)"
    )


def downgrade() -> None:
    # Nothing is known about these but where they are in the mailbox
    op.execute("DELETE FROM job_email WHERE kind = 'other'")
    _allow(KINDS)
