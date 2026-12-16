"""Drop tailored_output.pdf_path: PDFs are made on request, never stored (JOB-53).

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-16 23:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_column("tailored_output", "pdf_path")


def downgrade() -> None:
    op.add_column("tailored_output", sa.Column("pdf_path", sa.Text(), nullable=True))
