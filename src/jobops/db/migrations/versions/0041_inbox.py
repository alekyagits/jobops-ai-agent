"""Roles from the board-check inbox: inbox_role and inbox_run (JOB-150).

``inbox_role`` is personal: the role ``jobops_person`` may read the rows of the person's own
profiles and change none. ``inbox_run`` is the system's, like ``run``. A listing from the inbox
belongs to one person, like a job added by hand.

Revision ID: 0041
Revises: 0040
Create Date: 2026-12-29 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0041"
down_revision: str | None = "0040"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

ROLE = "jobops_person"


def _personal_listings(rule: str) -> None:
    name = op.f("ck_posting_source_added_by")
    op.drop_constraint(name, "posting_source", type_="check")
    op.create_check_constraint(name, "posting_source", f"({rule}) = (added_by IS NOT NULL)")


def upgrade() -> None:
    _personal_listings("source IN ('manual', 'inbox')")
    op.create_table(
        "inbox_role",
        sa.Column("id", sa.BigInteger(), nullable=False),
        sa.Column("profile_id", sa.Integer(), nullable=False),
        sa.Column("posting_id", sa.BigInteger(), nullable=False),
        sa.Column("company_key", sa.String(length=200), nullable=False),
        sa.Column("req_id", sa.String(length=200)),
        sa.Column("official_url", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("fit", sa.String(length=16), nullable=False),
        sa.Column("status", sa.String(length=16), nullable=False),
        sa.Column("sponsorship", sa.String(length=32), nullable=False),
        sa.Column("rank", sa.Integer()),
        sa.Column("why", sa.Text(), nullable=False),
        sa.Column("notes", sa.Text(), nullable=False),
        sa.Column("salary", postgresql.JSONB(none_as_null=True)),
        sa.Column("experience_note", sa.Text()),
        sa.Column("first_seen", sa.Date()),
        sa.Column("last_verified", sa.Date(), nullable=False),
        sa.Column("deadline", sa.Date()),
        sa.Column("reported_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("saved_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "fit IN ('in_band', 'stretch', 'flagged', 'second_tier')",
            name=op.f("ck_inbox_role_fit"),
        ),
        sa.CheckConstraint(
            "status IN ('live', 'closed', 'unverified')", name=op.f("ck_inbox_role_status")
        ),
        sa.CheckConstraint(
            "sponsorship IN ('unstated', 'barred', 'citizenship_or_clearance', 'other')",
            name=op.f("ck_inbox_role_sponsorship"),
        ),
        sa.ForeignKeyConstraint(
            ["profile_id"],
            ["profile.id"],
            name=op.f("fk_inbox_role_profile_id_profile"),
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["posting_id"],
            ["posting.id"],
            name=op.f("fk_inbox_role_posting_id_posting"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_inbox_role")),
        sa.UniqueConstraint(
            "profile_id", "company_key", "req_id", name="uq_inbox_role_profile_id_company_req"
        ),
    )
    op.create_index("ix_inbox_role_posting_id", "inbox_role", ["posting_id"])
    op.execute(f"GRANT SELECT ON inbox_role TO {ROLE}")
    op.execute("ALTER TABLE inbox_role ENABLE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY own_rows ON inbox_role TO {ROLE}"  # noqa: S608 - constants
        " USING (profile_id IN (SELECT id FROM profile))"
    )
    op.create_table(
        "inbox_run",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False),
        sa.Column("run_id", sa.String(length=100)),
        sa.Column("result", sa.String(length=16), nullable=False),
        sa.Column("problem", sa.Text()),
        *(
            sa.Column(name, sa.Integer(), server_default="0", nullable=False)
            for name in ("received", "inserted", "updated", "closed", "skipped")
        ),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("result IN ('imported', 'rejected')", name=op.f("ck_inbox_run_result")),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_inbox_run")),
        sa.UniqueConstraint("path", name="uq_inbox_run_path"),
        sa.UniqueConstraint("run_id", name="uq_inbox_run_run_id"),
    )


def downgrade() -> None:
    """The jobs stay, and so do applications; a job only the inbox listed loses its listing."""
    op.drop_table("inbox_run")
    op.drop_table("inbox_role")
    op.execute("DELETE FROM posting_source WHERE source = 'inbox'")
    _personal_listings("source = 'manual'")
