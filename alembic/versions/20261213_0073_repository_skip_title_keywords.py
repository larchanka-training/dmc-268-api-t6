"""Store repository title-keyword skip list, empty by default (#447 Part 1).

Revision ID: 20261213_0073
Revises: 20261110_0072
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20261213_0073"
down_revision = "20261110_0072"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "repositories",
        sa.Column(
            "skip_title_keywords",
            postgresql.ARRAY(sa.String(length=100)),
            server_default=sa.text("'{}'"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("repositories", "skip_title_keywords")
