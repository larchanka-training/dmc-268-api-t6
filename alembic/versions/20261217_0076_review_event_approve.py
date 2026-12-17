"""Add ``approve`` value to the ``review_event`` PostgreSQL ENUM (#463).

Revision ID: 20261217_0076
Revises: 20261215_0075
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20261217_0076"
down_revision = "20261215_0075"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # PostgreSQL 12+ supports ALTER TYPE ADD VALUE inside a transaction block as long as
    # the new label is committed before any row writes use it. Avoiding autocommit_block()
    # keeps migration tests running inside outer connection transactions working.
    op.execute("ALTER TYPE review_event ADD VALUE IF NOT EXISTS 'approve'")


def downgrade() -> None:
    remaining = op.get_bind().scalar(
        sa.text("SELECT count(*) FROM repositories WHERE review_event::text = 'approve'")
    )
    if remaining:
        raise RuntimeError(
            "Cannot downgrade 20261217_0076 while repositories use review_event = 'approve'; "
            "switch those repositories to 'comment' or 'request_changes' first"
        )
    op.execute("ALTER TYPE review_event RENAME TO review_event_old")
    op.execute("CREATE TYPE review_event AS ENUM ('comment', 'request_changes')")
    op.execute("ALTER TABLE repositories ALTER COLUMN review_event DROP DEFAULT")
    op.execute(
        "ALTER TABLE repositories ALTER COLUMN review_event "
        "TYPE review_event USING review_event::text::review_event"
    )
    op.execute("ALTER TABLE repositories ALTER COLUMN review_event SET DEFAULT 'comment'")
    op.execute("DROP TYPE review_event_old")
