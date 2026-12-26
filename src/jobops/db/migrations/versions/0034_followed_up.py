"""When the person last asked a company about their application (JOB-139).

Empty until they say so on the tracker page. The role ``jobops_person`` may already update
its own applications.

Revision ID: 0034
Revises: 0033
Create Date: 2026-12-26 21:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0034"
down_revision: str | None = "0033"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("application", sa.Column("followed_up_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("application", "followed_up_at")
