"""Let usage_events belong to a rules simulation instead of a run (#311).

Revision ID: 20261215_0076
Revises: 20261215_0075
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261215_0076"
down_revision = "20261215_0075"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("usage_events", sa.Column("rules_simulation_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "usage_events_rules_simulation_id_fkey",
        "usage_events",
        "rules_simulations",
        ["rules_simulation_id"],
        ["id"],
    )
    op.alter_column("usage_events", "run_id", existing_type=sa.Uuid(), nullable=True)
    op.create_check_constraint(
        "ck_usage_events_one_source",
        "usage_events",
        "num_nonnulls(run_id, rules_simulation_id) = 1",
    )
    op.create_index(
        "ix_usage_events_rules_simulation_id",
        "usage_events",
        ["rules_simulation_id"],
        postgresql_where=sa.text("rules_simulation_id IS NOT NULL"),
    )


def downgrade() -> None:
    remaining = op.get_bind().scalar(
        sa.text("SELECT count(*) FROM usage_events WHERE rules_simulation_id IS NOT NULL")
    )
    if remaining:
        raise RuntimeError(
            "Cannot downgrade 20261215_0076 while usage_events holds spend of rules simulations; "
            "archive and delete those rows first"
        )
    op.drop_index("ix_usage_events_rules_simulation_id", table_name="usage_events")
    op.drop_constraint("ck_usage_events_one_source", "usage_events", type_="check")
    op.alter_column("usage_events", "run_id", existing_type=sa.Uuid(), nullable=False)
    op.drop_constraint("usage_events_rules_simulation_id_fkey", "usage_events", type_="foreignkey")
    op.drop_column("usage_events", "rules_simulation_id")
