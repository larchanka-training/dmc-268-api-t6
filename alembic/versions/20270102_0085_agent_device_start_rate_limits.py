"""Shared PostgreSQL rate-limit counters for POST /api/agent/device/start (#602).

Revision ID: 20270102_0085
Revises: 20261230_0082
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "20270102_0085"
down_revision = "20261230_0082"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "auth_agent_device_start_rate_limits",
        sa.Column("bucket_key", sa.String(80), primary_key=True),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "attempts > 0",
            name="ck_auth_agent_device_start_rate_limits_attempts_positive",
        ),
    )
    op.create_index(
        "ix_auth_agent_device_start_rate_limits_window_start",
        "auth_agent_device_start_rate_limits",
        ["window_start"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_auth_agent_device_start_rate_limits_window_start",
        table_name="auth_agent_device_start_rate_limits",
    )
    op.drop_table("auth_agent_device_start_rate_limits")
