"""job_status.applied_at: when a job first reached an applied stage (weekly progress)

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-02
"""
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("job_status", sa.Column("applied_at", sa.DateTime(timezone=True)))
    # Best guess for jobs tracked before this: their last change.
    op.execute("UPDATE job_status SET applied_at = updated_at "
               "WHERE status IN ('applied', 'interviewing', 'offer', 'rejected')")


def downgrade() -> None:
    op.drop_column("job_status", "applied_at")
