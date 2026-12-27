"""The chat about a tailored resume: chat_turn (JOB-143).

Personal: the role ``jobops_person`` reaches only rows of the person's own profiles.

Revision ID: 0038
Revises: 0037
Create Date: 2026-12-27 16:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0038"
down_revision: str | None = "0037"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLE = "jobops_person"


def upgrade() -> None:
    op.create_table(
        "chat_turn",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("profile_id", sa.Integer(), nullable=False),
        sa.Column("posting_id", sa.BigInteger(), nullable=False),
        sa.Column("asked", sa.Text(), nullable=False),
        sa.Column("asked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("problem", sa.Text()),
        sa.Column("answer", sa.Text()),
        sa.Column("proposal", postgresql.JSONB()),
        sa.Column("changes", postgresql.JSONB(), server_default="[]", nullable=False),
        sa.Column("based_on", sa.DateTime(timezone=True)),
        sa.Column("decision", sa.String(length=16)),
        sa.CheckConstraint(
            "state IN ('waiting', 'working', 'done', 'failed')", name=op.f("ck_chat_turn_state")
        ),
        sa.CheckConstraint(
            "decision IN ('applied', 'discarded', 'replaced')", name=op.f("ck_chat_turn_decision")
        ),
        sa.ForeignKeyConstraint(
            ["posting_id"],
            ["posting.id"],
            name=op.f("fk_chat_turn_posting_id_posting"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["profile_id"],
            ["profile.id"],
            name=op.f("fk_chat_turn_profile_id_profile"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_chat_turn")),
    )
    op.create_index("ix_chat_turn_profile_id_posting_id", "chat_turn", ["profile_id", "posting_id"])
    op.create_index("ix_chat_turn_posting_id", "chat_turn", ["posting_id"])
    op.create_index(
        "uq_chat_turn_active",
        "chat_turn",
        ["profile_id", "posting_id"],
        unique=True,
        postgresql_where=sa.text("state IN ('waiting', 'working')"),
    )
    op.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON chat_turn TO {ROLE}")
    op.execute(f"GRANT USAGE ON SEQUENCE chat_turn_id_seq TO {ROLE}")
    op.execute("ALTER TABLE chat_turn ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY own_rows ON chat_turn TO {ROLE}"  # noqa: S608 - constants
        " USING (profile_id IN (SELECT id FROM profile))"
    )


def downgrade() -> None:
    op.drop_table("chat_turn")
