"""Add cross-run finding identity and comment thread status columns (#321 Part 1).

Revision ID: 20270102_0084
Revises: 20261230_0082
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20270102_0084"
down_revision = "20261230_0082"
branch_labels = None
depends_on = None

_PUBLICATION_ACTION_CHECK = (
    "publication_action IN ('publish_inline', 'publish_body', 'suppressed_duplicate', 'dropped')"
)
_THREAD_STATUS_CHECK = (
    "thread_status IN ('ACTIVE', 'PERSISTING', 'HUMAN_DISCUSSION', "
    "'RESOLVED_BY_USER', 'RESOLVED_BY_BOT', 'NOT_FOUND')"
)


def upgrade() -> None:
    op.add_column("findings", sa.Column("finding_fingerprint", sa.CHAR(64), nullable=True))
    op.add_column("findings", sa.Column("anchor_code_hash", sa.CHAR(64), nullable=True))
    op.add_column(
        "findings",
        sa.Column("occurrence_index", sa.Integer(), server_default="0", nullable=False),
    )
    op.add_column("findings", sa.Column("linked_comment_id", sa.Uuid(), nullable=True))
    op.add_column(
        "findings",
        sa.Column(
            "publication_action",
            sa.String(32),
            server_default="publish_inline",
            nullable=False,
        ),
    )
    op.execute(
        "UPDATE findings SET publication_action = "
        "CASE WHEN drop_reason IS NOT NULL THEN 'dropped' ELSE 'publish_body' END "
        "WHERE NOT inline_comment"
    )
    op.create_foreign_key(
        "fk_findings_linked_comment_id",
        "findings",
        "comments",
        ["linked_comment_id"],
        ["id"],
    )
    op.create_check_constraint(
        "ck_findings_publication_action", "findings", _PUBLICATION_ACTION_CHECK
    )
    op.create_index("ix_findings_fingerprint", "findings", ["finding_fingerprint"])
    op.create_index("ix_findings_linked_comment_id", "findings", ["linked_comment_id"])

    op.add_column(
        "comments",
        sa.Column("thread_status", sa.String(32), server_default="ACTIVE", nullable=False),
    )
    op.add_column("comments", sa.Column("last_seen_run_id", sa.Uuid(), nullable=True))
    op.create_foreign_key(
        "fk_comments_last_seen_run_id", "comments", "runs", ["last_seen_run_id"], ["id"]
    )
    op.create_check_constraint("ck_comments_thread_status", "comments", _THREAD_STATUS_CHECK)
    op.create_index("ix_comments_thread_status", "comments", ["thread_status"])


def downgrade() -> None:
    op.drop_index("ix_comments_thread_status", table_name="comments")
    op.drop_constraint("ck_comments_thread_status", "comments", type_="check")
    op.drop_constraint("fk_comments_last_seen_run_id", "comments", type_="foreignkey")
    op.drop_column("comments", "last_seen_run_id")
    op.drop_column("comments", "thread_status")

    op.drop_index("ix_findings_linked_comment_id", table_name="findings")
    op.drop_index("ix_findings_fingerprint", table_name="findings")
    op.drop_constraint("ck_findings_publication_action", "findings", type_="check")
    op.drop_constraint("fk_findings_linked_comment_id", "findings", type_="foreignkey")
    op.drop_column("findings", "publication_action")
    op.drop_column("findings", "linked_comment_id")
    op.drop_column("findings", "occurrence_index")
    op.drop_column("findings", "anchor_code_hash")
    op.drop_column("findings", "finding_fingerprint")
