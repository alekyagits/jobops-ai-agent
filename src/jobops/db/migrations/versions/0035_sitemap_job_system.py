"""Companies read from the sitemap of their career site (JOB-140).

Revision ID: 0035
Revises: 0034
Create Date: 2026-12-27 10:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0035"
down_revision: str | None = "0034"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BEFORE = (
    "greenhouse",
    "lever",
    "ashby",
    "smartrecruiters",
    "workable",
    "keka",
    "eightfold",
    "oracle",
)


def _allow(names: Sequence[str]) -> None:
    op.drop_constraint(op.f("ck_company_ats"), "company", type_="check")
    listed = ", ".join(f"'{name}'" for name in names)
    op.create_check_constraint(op.f("ck_company_ats"), "company", f"ats IN ({listed})")


def upgrade() -> None:
    _allow((*BEFORE, "sitemap", "unknown"))


def downgrade() -> None:
    # The companies stay, for their postings; without a job system they are not fetched
    op.execute("UPDATE company SET ats = 'unknown', watchlist = false WHERE ats = 'sitemap'")
    _allow((*BEFORE, "unknown"))
