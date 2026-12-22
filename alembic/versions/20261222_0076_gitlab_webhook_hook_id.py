"""Add nullable webhook_hook_id to gitlab_connections for auto project hooks (#375 Part 2).

Revision ID: 20261222_0076
Revises: 20261215_0075
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261222_0076"
down_revision = "20261215_0075"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "gitlab_connections",
        sa.Column("webhook_hook_id", sa.BIGINT(), nullable=True),
    )
    op.create_check_constraint(
        "ck_gitlab_connections_webhook_hook_id_positive",
        "gitlab_connections",
        "webhook_hook_id IS NULL OR webhook_hook_id > 0",
    )


def downgrade() -> None:
    op.drop_constraint(
        "ck_gitlab_connections_webhook_hook_id_positive",
        "gitlab_connections",
        type_="check",
    )
    op.drop_column("gitlab_connections", "webhook_hook_id")
