"""Store the result of a rules simulation (#311).

Revision ID: 20261226_0080
Revises: 20261215_0078
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261226_0080"
down_revision = "20261215_0078"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("rules_simulations", sa.Column("findings", JSONB(), nullable=True))
    op.add_column("rules_simulations", sa.Column("stop_reason", sa.String(32), nullable=True))
    # Only after a downgrade of this revision: the result of these rows is gone.
    op.execute(
        "UPDATE rules_simulations SET status = 'failed', error_code = 'internal_error' "
        "WHERE status = 'succeeded'"
    )
    op.create_check_constraint(
        "ck_rules_simulations_findings",
        "rules_simulations",
        "(status = 'succeeded') = (findings IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_rules_simulations_stop_reason",
        "rules_simulations",
        "stop_reason IS NULL OR (status = 'succeeded' "
        "AND stop_reason IN ('all_changes_ignored', 'diff_too_large'))",
    )


def downgrade() -> None:
    op.drop_constraint("ck_rules_simulations_stop_reason", "rules_simulations", type_="check")
    op.drop_constraint("ck_rules_simulations_findings", "rules_simulations", type_="check")
    op.drop_column("rules_simulations", "stop_reason")
    op.drop_column("rules_simulations", "findings")
