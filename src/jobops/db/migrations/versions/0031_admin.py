"""An admin, requests to join, closed accounts and a record of changes (JOB-128).

The Users page works as the role ``jobops_admin``, which reaches accounts and nothing of what
people keep in JobOps. It cannot make anyone an admin or change an address, not even by
mistake: those columns are not among its rights. Of a profile it may read the places, to show
the country.

Revision ID: 0031
Revises: 0030
Create Date: 2026-12-26 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0031"
down_revision: str | None = "0030"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLE = "jobops_admin"
RIGHTS = {
    "app_user": "SELECT, INSERT (name, email, google_sub), UPDATE (google_sub, closed_at)",
    "user_session": "SELECT (user_id, created_at, last_seen_at), DELETE",
    "user_password": "SELECT (user_id), INSERT, DELETE",
    "authenticator": "SELECT (user_id), DELETE",
    "backup_code": "SELECT (user_id), DELETE",
    "email_link": "SELECT (user_id), DELETE",
    "pending_sign_in": "SELECT (user_id), DELETE",
    "agent_key": "SELECT (user_id), DELETE",
    "access_request": "SELECT, DELETE",
    "account_event": "SELECT, INSERT",
    "profile": "SELECT (user_id, locations)",
    "onboarding": "SELECT (user_id, region)",
}
#: These have row-level security; the columns above are the limit here
ALL_ROWS = ("app_user", "profile", "onboarding")
SEQUENCES = ("app_user_id_seq", "account_event_id_seq")


def upgrade() -> None:
    from jobops.users import CREATE_ADMIN_ROLE

    op.add_column(
        "app_user",
        sa.Column("is_admin", sa.Boolean(), server_default=sa.false(), nullable=False),
    )
    op.add_column("app_user", sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint(
        op.f("ck_app_user_open_admin"), "app_user", "NOT (is_admin AND closed_at IS NOT NULL)"
    )
    op.execute("UPDATE app_user SET is_admin = true WHERE name = 'owner'")

    op.create_table(
        "access_request",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("email", sa.String(length=254), nullable=False),
        sa.Column("password_hash", sa.String(length=200), nullable=True),
        sa.Column("google_sub", sa.String(length=255), nullable=True),
        sa.Column("token_hash", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("proven_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("email = lower(email)", name=op.f("ck_access_request_email")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_access_request")),
        sa.UniqueConstraint("token_hash", name=op.f("uq_access_request_token_hash")),
    )
    op.create_index(
        "uq_access_request_proven_email",
        "access_request",
        ["email"],
        unique=True,
        postgresql_where=sa.text("proven_at IS NOT NULL"),
    )
    op.create_table(
        "account_event",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("happened_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("subject", sa.String(length=64), nullable=False),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_account_event")),
    )

    op.execute(CREATE_ADMIN_ROLE)
    op.execute(f"GRANT USAGE ON SCHEMA public TO {ROLE}")
    for table, rights in RIGHTS.items():
        op.execute(f"GRANT {rights} ON {table} TO {ROLE}")
    for table in ALL_ROWS:
        op.execute(f"CREATE POLICY accounts ON {table} TO {ROLE} USING (true)")
    for sequence in SEQUENCES:
        op.execute(f"GRANT USAGE ON SEQUENCE {sequence} TO {ROLE}")


def downgrade() -> None:
    """The role stays: another database on this server may use it. A closed account would be
    open to an earlier version, so its address goes."""
    for sequence in SEQUENCES:
        op.execute(f"REVOKE ALL ON SEQUENCE {sequence} FROM {ROLE}")
    for table in ALL_ROWS:
        op.execute(f"DROP POLICY accounts ON {table}")
    for table in RIGHTS:
        op.execute(f"REVOKE ALL ON {table} FROM {ROLE}")
    op.execute(f"REVOKE ALL ON SCHEMA public FROM {ROLE}")
    op.drop_table("account_event")
    op.drop_table("access_request")
    op.execute("UPDATE app_user SET email = NULL WHERE closed_at IS NOT NULL")
    op.drop_constraint(op.f("ck_app_user_open_admin"), "app_user", type_="check")
    op.drop_column("app_user", "closed_at")
    op.drop_column("app_user", "is_admin")
