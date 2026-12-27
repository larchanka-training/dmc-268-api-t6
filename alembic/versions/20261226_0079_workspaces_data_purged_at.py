"""Add workspaces.data_purged_at for workspace deletion data purge (#551).

Revision ID: 20261226_0079
Revises: 20261226_0080
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261226_0079"
down_revision = "20261226_0080"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "workspaces",
        sa.Column("data_purged_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("workspaces", "data_purged_at")
