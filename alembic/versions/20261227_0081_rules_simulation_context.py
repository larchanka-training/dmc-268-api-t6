"""Store what the review model of a rules simulation was given (#311).

Revision ID: 20261227_0081
Revises: 20261226_0079
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

from alembic import op

revision = "20261227_0081"
down_revision = "20261226_0079"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("rules_simulations", sa.Column("context", JSONB(), nullable=True))
    op.create_check_constraint(
        "ck_rules_simulations_context",
        "rules_simulations",
        "context IS NULL OR status = 'succeeded'",
    )


def downgrade() -> None:
    op.drop_constraint("ck_rules_simulations_context", "rules_simulations", type_="check")
    op.drop_column("rules_simulations", "context")
    # The previous code refuses a finding with a field it does not know.
    op.execute(
        "UPDATE rules_simulations SET findings = ("
        "SELECT COALESCE(jsonb_agg("
        "finding - 'verification' - 'requirement_refs' ORDER BY position), '[]'::jsonb) "
        "FROM jsonb_array_elements(findings) WITH ORDINALITY AS stored (finding, position)) "
        "WHERE findings IS NOT NULL"
    )
