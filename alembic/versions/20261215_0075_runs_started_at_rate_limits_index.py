"""Add partial index on runs.started_at for RunGuard T5 rate-limit windows (#314 Part 2).

Revision ID: 20261215_0075
Revises: 20261214_0074
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261215_0075"
down_revision = "20261214_0074"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_runs_started_at_rate_limits",
        "runs",
        ["started_at"],
        postgresql_where=sa.text("trigger IN ('webhook', 'manual')"),
    )


def downgrade() -> None:
    op.drop_index("ix_runs_started_at_rate_limits", table_name="runs")
