"""Users, and row-level security between them (JOB-100).

Everything stored so far belongs to the first user, ``owner``. The role ``jobops_person`` is
what the app becomes for one person (``jobops.users``): it sees rows of the person named by
the setting ``jobops.user_id`` and, without one, none at all.

A table made later is out of its reach until a migration grants it.

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-25 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLE = "jobops_person"
ME = "NULLIF(current_setting('jobops.user_id', true), '')::integer"
# Each looks at a table that has a policy itself, so it finds the person's own rows only.
MY_PROFILE = "profile_id IN (SELECT id FROM profile)"
MY_APPLICATION = "application_id IN (SELECT id FROM application)"
ALL = "SELECT, INSERT, UPDATE, DELETE"

#: table -> what the person may do with it, and with which rows
PERSONAL: dict[str, tuple[str, str]] = {
    "app_user": ("SELECT", f"id = {ME}"),
    "profile": ("SELECT", f"user_id = {ME}"),
    "experience_entry": ("SELECT", MY_PROFILE),
    "base_resume": ("SELECT", MY_PROFILE),
    "prescore": ("SELECT", MY_PROFILE),
    "eval_result": ("SELECT", MY_PROFILE),
    "agent_score": (ALL, MY_PROFILE),
    "application": (ALL, MY_PROFILE),
    "job_note": (ALL, MY_PROFILE),
    "tailored_output": (ALL, MY_PROFILE),
    "role_resume": (ALL, MY_PROFILE),
    "tailor_request": (ALL, MY_PROFILE),
    "eval_label": (ALL, MY_PROFILE),
    "application_event": ("SELECT, INSERT", MY_APPLICATION),
    "job_email": (ALL, f"user_id = {ME}"),
    "job_email_candidate": (
        ALL,
        f"{MY_APPLICATION} AND job_email_id IN (SELECT id FROM job_email)",  # noqa: S608 - constants
    ),
    # Shared, except what only another person added by hand
    "posting_source": ("SELECT", f"added_by IS NULL OR added_by = {ME}"),
    "posting": (
        "SELECT",
        # An old job can have lost its listing to a newer copy; a score still makes it theirs.
        # IN, not EXISTS: PostgreSQL then looks the ids up once per query, not once per job.
        "id IN (SELECT posting_id FROM posting_source) OR id IN (SELECT posting_id FROM prescore)",
    ),
    "job_skills": ("SELECT", "job_id IN (SELECT id FROM posting)"),
}
SHARED = ("company",)
WITH_IDS = (
    "agent_score",
    "application",
    "application_event",
    "job_note",
    "tailored_output",
    "role_resume",
    "tailor_request",
    "eval_label",
    "job_email",
)


def upgrade() -> None:
    from jobops.users import CREATE_ROLE

    op.create_table(
        "app_user",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_app_user")),
        sa.UniqueConstraint("name", name=op.f("uq_app_user_name")),
    )
    op.execute("INSERT INTO app_user (name) VALUES ('owner')")

    for table in ("profile", "job_email"):
        op.add_column(table, sa.Column("user_id", sa.Integer(), nullable=True))
        op.execute(f"UPDATE {table} SET user_id = (SELECT id FROM app_user)")  # noqa: S608
        op.alter_column(table, "user_id", nullable=False)
        op.create_foreign_key(
            op.f(f"fk_{table}_user_id_app_user"),
            table,
            "app_user",
            ["user_id"],
            ["id"],
            ondelete="CASCADE",
        )
    op.create_index("ix_profile_user_id", "profile", ["user_id"])
    # The same message can reach two people.
    op.drop_constraint(op.f("uq_job_email_message_id"), "job_email", type_="unique")
    op.create_unique_constraint(
        "uq_job_email_user_id_message_id", "job_email", ["user_id", "message_id"]
    )

    op.add_column("posting_source", sa.Column("added_by", sa.Integer(), nullable=True))
    op.create_foreign_key(
        op.f("fk_posting_source_added_by_app_user"),
        "posting_source",
        "app_user",
        ["added_by"],
        ["id"],
        ondelete="CASCADE",
    )
    op.execute(
        "UPDATE posting_source SET added_by = u.id, external_id = u.id || ':' || external_id"
        " FROM app_user AS u WHERE source = 'manual'"
    )
    op.create_check_constraint(
        op.f("ck_posting_source_added_by"),
        "posting_source",
        "(source = 'manual') = (added_by IS NOT NULL)",
    )

    op.execute(CREATE_ROLE)
    op.execute(f"GRANT USAGE ON SCHEMA public TO {ROLE}")
    for table, (rights, rows) in PERSONAL.items():
        op.execute(f"GRANT {rights} ON {table} TO {ROLE}")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"CREATE POLICY own_rows ON {table} TO {ROLE} USING ({rows})")
    for table in SHARED:
        op.execute(f"GRANT SELECT ON {table} TO {ROLE}")
    for table in WITH_IDS:
        op.execute(f"GRANT USAGE ON SEQUENCE {table}_id_seq TO {ROLE}")


def downgrade() -> None:
    """The role stays: another database on this server may use it."""
    for table in WITH_IDS:
        op.execute(f"REVOKE ALL ON SEQUENCE {table}_id_seq FROM {ROLE}")
    for table in (*PERSONAL, *SHARED):
        op.execute(f"REVOKE ALL ON {table} FROM {ROLE}")
    for table in PERSONAL:
        op.execute(f"DROP POLICY own_rows ON {table}")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
    op.execute(f"REVOKE ALL ON SCHEMA public FROM {ROLE}")

    op.drop_constraint(op.f("ck_posting_source_added_by"), "posting_source", type_="check")
    op.execute(
        "UPDATE posting_source SET external_id = split_part(external_id, ':', 2)"
        " WHERE source = 'manual'"
    )
    op.drop_column("posting_source", "added_by")
    op.drop_constraint("uq_job_email_user_id_message_id", "job_email", type_="unique")
    op.create_unique_constraint(op.f("uq_job_email_message_id"), "job_email", ["message_id"])
    op.drop_column("job_email", "user_id")
    op.drop_column("profile", "user_id")
    op.drop_table("app_user")
