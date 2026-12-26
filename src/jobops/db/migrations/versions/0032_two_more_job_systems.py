"""Companies on Eightfold and Oracle Recruiting (JOB-133).

Revision ID: 0032
Revises: 0031
Create Date: 2026-12-26 14:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0032"
down_revision: str | None = "0031"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BEFORE = ("greenhouse", "lever", "ashby", "smartrecruiters", "workable", "keka", "unknown")
NEW = ("eightfold", "oracle")


def _allow(names: Sequence[str]) -> None:
    op.drop_constraint(op.f("ck_company_ats"), "company", type_="check")
    listed = ", ".join(f"'{name}'" for name in names)
    op.create_check_constraint(op.f("ck_company_ats"), "company", f"ats IN ({listed})")


def upgrade() -> None:
    _allow((*BEFORE[:-1], *NEW, "unknown"))


def downgrade() -> None:
    # The companies stay, for their postings; without a job system they are not fetched
    op.execute(
        "UPDATE company SET ats = 'unknown', watchlist = false WHERE ats IN ('eightfold', 'oracle')"
    )
    _allow(BEFORE)
