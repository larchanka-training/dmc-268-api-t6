"""Mark summary-only stops explicitly in context_payloads.summary and re-index (#627).

Backfills pre-#627 summary-only stop rows (``status == summary_only`` without
``reviewable_lines``) with ``summary_only_stop: true``, then rebuilds
``ix_context_payloads_summary_only_stop`` to match ``summary_only_stop_conditions``.

Revision ID: 20261214_0074
Revises: 20261213_0073
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261214_0074"
down_revision = "20261213_0073"
branch_labels = None
depends_on = None

_INDEX = "ix_context_payloads_summary_only_stop"
_NEW_WHERE = (
    "(summary ->> 'status') = 'summary_only' AND (summary -> 'summary_only_stop') = 'true'::jsonb"
)
_OLD_WHERE = "(summary ->> 'status') = 'summary_only' AND NOT (summary ? 'reviewable_lines')"


def upgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE context_payloads "
            "SET summary = jsonb_set(summary, '{summary_only_stop}', 'true'::jsonb, true) "
            "WHERE (summary ->> 'status') = 'summary_only' "
            "AND NOT (summary ? 'reviewable_lines') "
            "AND (summary -> 'summary_only_stop') IS DISTINCT FROM 'true'::jsonb"
        )
    )
    op.drop_index(_INDEX, table_name="context_payloads")
    op.create_index(
        _INDEX,
        "context_payloads",
        ["run_id"],
        postgresql_where=sa.text(_NEW_WHERE),
    )


def downgrade() -> None:
    op.drop_index(_INDEX, table_name="context_payloads")
    op.create_index(
        _INDEX,
        "context_payloads",
        ["run_id"],
        postgresql_where=sa.text(_OLD_WHERE),
    )
