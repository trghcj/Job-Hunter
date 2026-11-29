"""drafts: a resume summary aimed at the job, next to the cover letter

Revision ID: 0009
Revises: 0008
Create Date: 2026-11-29
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Drafts made before this stay without a summary until the user clicks Redo.
    op.add_column("drafts", sa.Column("summary", sa.Text))


def downgrade() -> None:
    op.drop_column("drafts", "summary")
