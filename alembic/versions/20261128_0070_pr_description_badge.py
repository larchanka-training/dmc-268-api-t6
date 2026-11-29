"""Store the pull request description badge toggle, off by default (#455).

Revision ID: 20261128_0070
Revises: 20261117_0069
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261128_0070"
down_revision = "20261117_0069"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "repositories",
        sa.Column(
            "pr_description_badge",
            sa.BOOLEAN(),
            server_default=sa.text("false"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("repositories", "pr_description_badge")
