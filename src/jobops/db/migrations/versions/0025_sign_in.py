"""Sign-in with Google: invites, sessions and one agent key for each user (JOB-101).

The role ``jobops_person`` gets no rights on the two new tables: only the sign-in itself
reads them. Both hold a hash, so a copy of the database opens nothing.

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-25 15:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("app_user", sa.Column("email", sa.String(length=254), nullable=True))
    op.add_column("app_user", sa.Column("google_sub", sa.String(length=255), nullable=True))
    op.create_unique_constraint(op.f("uq_app_user_email"), "app_user", ["email"])
    op.create_unique_constraint(op.f("uq_app_user_google_sub"), "app_user", ["google_sub"])
    op.create_check_constraint(op.f("ck_app_user_email"), "app_user", "email = lower(email)")

    op.create_table(
        "user_session",
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["app_user.id"],
            name=op.f("fk_user_session_user_id_app_user"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("token_hash", name=op.f("pk_user_session")),
    )
    op.create_index("ix_user_session_user_id", "user_session", ["user_id"])
    op.create_table(
        "agent_key",
        sa.Column("user_id", sa.Integer(), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["app_user.id"],
            name=op.f("fk_agent_key_user_id_app_user"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_agent_key")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_agent_key_token_hash")),
    )


def downgrade() -> None:
    op.drop_table("agent_key")
    op.drop_table("user_session")
    op.drop_constraint(op.f("ck_app_user_email"), "app_user", type_="check")
    op.drop_column("app_user", "google_sub")
    op.drop_column("app_user", "email")
