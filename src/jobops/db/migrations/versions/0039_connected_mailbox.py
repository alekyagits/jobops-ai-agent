"""Each user's own mailbox: connected_mailbox (JOB-147).

The password is encrypted. Like the sessions, the table cannot be read by the role
``jobops_person``. The admin's role may delete a row, when it ends someone's access, but not
read an address.

Revision ID: 0039
Revises: 0038
Create Date: 2026-12-28 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0039"
down_revision: str | None = "0038"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ADMIN_ROLE = "jobops_admin"


def upgrade() -> None:
    op.create_table(
        "connected_mailbox",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("address", sa.String(length=254), nullable=False),
        sa.Column("password", sa.String(length=200), nullable=False),
        sa.Column("connected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("problem", sa.String(length=16), nullable=True),
        sa.CheckConstraint(
            "problem IN ('refused', 'unreachable', 'unreadable')",
            name=op.f("ck_connected_mailbox_problem"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["app_user.id"],
            name=op.f("fk_connected_mailbox_user_id_app_user"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_connected_mailbox")),
    )
    op.execute(f"GRANT SELECT (user_id), DELETE ON connected_mailbox TO {ADMIN_ROLE}")


def downgrade() -> None:
    op.drop_table("connected_mailbox")
