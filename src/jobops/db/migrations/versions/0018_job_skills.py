"""The skills each job can be searched by: job_skills (JOB-83).

Revision ID: 0018
Revises: 0017
Create Date: 2026-12-20 13:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0018"
down_revision: str | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "job_skills",
        sa.Column("job_id", sa.BigInteger(), nullable=False),
        sa.Column("skill", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["posting.id"],
            name=op.f("fk_job_skills_job_id_posting"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("job_id", "skill", name=op.f("pk_job_skills")),
    )
    op.create_index("ix_job_skills_skill", "job_skills", ["skill"])


def downgrade() -> None:
    op.drop_index("ix_job_skills_skill", table_name="job_skills")
    op.drop_table("job_skills")
