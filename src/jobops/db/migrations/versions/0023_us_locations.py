"""Stored postings get the new labels for US places (JOB-108).

A posting is identified by its company, title and locations. Without this, a stored job in
both Bengaluru and New York would come back in the next run as a new job, and what the
person did with the old one (saved, applied, scores, resumes) would be left behind.

Only data changes, so there is nothing to undo in a downgrade.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-25 11:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The code of the app, not a copy: the labels must be the ones the next run writes. A new
    # database has no postings, so a later change of that code cannot break this step.
    from jobops.postings.dedupe import job_key
    from jobops.postings.location import parse_location

    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT id, fingerprint, company_name, title, locations, work_mode FROM posting"
            " WHERE EXISTS (SELECT 1 FROM unnest(locations) AS label WHERE label !~ 'India$')"
        )
    ).all()
    for row in rows:
        labels = list(parse_location(row.locations, row.work_mode).labels)
        if labels == list(row.locations):
            continue
        new = {
            "id": row.id,
            "old": row.fingerprint,
            "new": job_key(row.company_name, row.title, labels),
            "labels": labels,
        }
        taken = conn.scalar(
            sa.text("SELECT 1 FROM posting WHERE fingerprint = :new AND id <> :id"), new
        )
        if taken:  # two stored jobs that differed only in spelling: the next run sorts it out
            continue
        conn.execute(
            sa.text("UPDATE posting SET locations = :labels, fingerprint = :new WHERE id = :id"),
            new,
        )
        conn.execute(
            sa.text("UPDATE eval_label SET fingerprint = :new WHERE fingerprint = :old"), new
        )


def downgrade() -> None:
    pass
