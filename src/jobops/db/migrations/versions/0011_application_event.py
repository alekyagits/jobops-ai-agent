"""The application tracker's history: application_event (JOB-49).

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-16 21:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

STATES = "('saved', 'applied', 'interviewing', 'offer', 'rejected', 'withdrawn')"


def upgrade() -> None:
    op.create_table(
        "application_event",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("application_id", sa.BigInteger(), nullable=False),
        sa.Column("from_state", sa.String(length=16), nullable=True),
        sa.Column("to_state", sa.String(length=16), nullable=False),
        sa.Column(
            "at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.CheckConstraint(f"from_state IN {STATES}", name=op.f("ck_application_event_from_state")),
        sa.CheckConstraint(f"to_state IN {STATES}", name=op.f("ck_application_event_to_state")),
        sa.ForeignKeyConstraint(
            ["application_id"],
            ["application.id"],
            name=op.f("fk_application_event_application_id_application"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_application_event")),
    )
    op.create_index(
        "ix_application_event_application_id", "application_event", ["application_id"], unique=False
    )
    # Jobs tracked before this have no history; it starts with the stage they are at.
    op.execute(
        "INSERT INTO application_event (application_id, to_state, at)"
        " SELECT id, state, changed_at FROM application ORDER BY changed_at, id"
    )


def downgrade() -> None:
    op.drop_index("ix_application_event_application_id", table_name="application_event")
    op.drop_table("application_event")
