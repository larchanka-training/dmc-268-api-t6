"""Store immutable linked GitHub issue snapshots per run (#433 Part 1).

Revision ID: 20261230_0082
Revises: 20261227_0081
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261230_0082"
down_revision = "20261227_0081"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "run_linked_issues",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("issues", postgresql.JSONB(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("run_id"),
    )


def downgrade() -> None:
    op.drop_table("run_linked_issues")
