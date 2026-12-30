"""The files of the inbox moved from runs/ to runs-usa/ (JOB-154).

Under their old paths the imported ones would look new, and be rejected for a known run_id.

Revision ID: 0042
Revises: 0041
Create Date: 2026-12-30 06:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0042"
down_revision: str | None = "0041"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "UPDATE inbox_run SET path = 'runs-usa/' || substr(path, 6) WHERE path LIKE 'runs/%'"
    )


def downgrade() -> None:
    op.execute(
        "UPDATE inbox_run SET path = 'runs/' || substr(path, 10) WHERE path LIKE 'runs-usa/%'"
    )
