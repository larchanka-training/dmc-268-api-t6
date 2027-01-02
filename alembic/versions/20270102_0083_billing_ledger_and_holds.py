"""Extend credit_ledger and add balance_holds, allocations, and withdrawal_attempts (#371).

Revision ID: 20270102_0083
Revises: 20261230_0082
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "20270102_0083"
down_revision = "20261230_0082"
branch_labels = None
depends_on = None

_NEW_LEDGER_KINDS = ("subscription_grant", "promo", "run_settlement", "expiry", "refund")
_HOLD_STATUS_ENUM = postgresql.ENUM("active", "released", name="balance_hold_status")
_WITHDRAWAL_STATUS_ENUM = postgresql.ENUM(
    "pending",
    "refund_failed",
    "succeeded",
    "closed_no_refund",
    "manual_payout_required",
    "disputed",
    name="withdrawal_attempt_status",
)
_OLD_KIND_CHECKS = {
    "ck_credit_ledger_top_up": ("kind != 'top_up' OR (amount_usd > 0 AND payment_id IS NOT NULL)"),
    "ck_credit_ledger_usage_debit": (
        "kind != 'usage_debit' OR (amount_usd < 0 AND usage_event_id IS NOT NULL)"
    ),
}
_NEW_LEDGER_CHECKS = (
    ("ck_credit_ledger_nonzero", "amount_usd <> 0"),
    (
        "ck_credit_ledger_subscription_grant",
        "kind::text != 'subscription_grant' OR (amount_usd > 0 AND expires_at IS NOT NULL)",
    ),
    (
        "ck_credit_ledger_promo",
        "kind::text != 'promo' OR (amount_usd > 0 AND expires_at IS NOT NULL)",
    ),
    (
        "ck_credit_ledger_run_settlement",
        "kind::text != 'run_settlement' OR (amount_usd < 0 AND run_id IS NOT NULL "
        "AND grant_id IS NOT NULL)",
    ),
    (
        "ck_credit_ledger_expiry",
        "kind::text != 'expiry' OR (amount_usd < 0 AND grant_id IS NOT NULL)",
    ),
    (
        "ck_credit_ledger_refund",
        "kind::text != 'refund' OR (amount_usd < 0 AND grant_id IS NOT NULL)",
    ),
)


def _extend_credit_ledger_columns_and_indexes() -> None:
    # PostgreSQL 12+ supports ALTER TYPE ADD VALUE inside a transaction block as long as
    # the new labels are not used in row writes or enum-typed CHECKs in the same tx.
    for kind in _NEW_LEDGER_KINDS:
        op.execute(sa.text(f"ALTER TYPE ledger_kind ADD VALUE IF NOT EXISTS '{kind}'"))

    op.add_column("credit_ledger", sa.Column("run_id", sa.Uuid(), nullable=True))
    op.add_column("credit_ledger", sa.Column("grant_id", sa.Uuid(), nullable=True))
    op.add_column(
        "credit_ledger", sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column("credit_ledger", sa.Column("idempotency_key", sa.String(255), nullable=True))
    op.create_foreign_key("fk_credit_ledger_run_id", "credit_ledger", "runs", ["run_id"], ["id"])
    op.create_foreign_key(
        "fk_credit_ledger_grant_id", "credit_ledger", "credit_ledger", ["grant_id"], ["id"]
    )

    op.drop_index("uq_credit_ledger_usage_event", table_name="credit_ledger")
    op.create_index(
        "uq_credit_ledger_usage_event_grant",
        "credit_ledger",
        ["usage_event_id", "grant_id", "kind"],
        unique=True,
        postgresql_where=sa.text("usage_event_id IS NOT NULL"),
    )
    op.create_index(
        "uq_credit_ledger_idempotency_key",
        "credit_ledger",
        ["idempotency_key"],
        unique=True,
        postgresql_where=sa.text("idempotency_key IS NOT NULL"),
    )
    op.create_index(
        "ix_credit_ledger_workspace_created", "credit_ledger", ["workspace_id", "created_at"]
    )
    op.create_index(
        "ix_credit_ledger_run_id",
        "credit_ledger",
        ["run_id"],
        postgresql_where=sa.text("run_id IS NOT NULL"),
    )
    op.create_index(
        "ix_credit_ledger_grant_id",
        "credit_ledger",
        ["grant_id"],
        postgresql_where=sa.text("grant_id IS NOT NULL"),
    )


def _add_credit_ledger_checks() -> None:
    for name, condition in _NEW_LEDGER_CHECKS:
        op.create_check_constraint(name, "credit_ledger", condition)


def _create_balance_holds_table() -> None:
    op.create_table(
        "balance_holds",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("plan_tier", sa.String(32), nullable=False),
        sa.Column("engine", sa.String(16), nullable=False),
        sa.Column("unit_price_usd", sa.Numeric(12, 6), nullable=False),
        sa.Column("engine_price_usd", sa.Numeric(12, 6), nullable=False),
        sa.Column("multiplier", sa.Integer(), server_default="1", nullable=False),
        sa.Column("price_usd", sa.Numeric(12, 6), nullable=False),
        sa.Column("charged_usd", sa.Numeric(12, 6), server_default="0", nullable=False),
        sa.Column("held_usd", sa.Numeric(12, 6), nullable=False),
        sa.Column("price_fixed", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("status", _HOLD_STATUS_ENUM, server_default="active", nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("released_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("multiplier >= 1", name="ck_balance_holds_multiplier_positive"),
        sa.CheckConstraint("unit_price_usd > 0", name="ck_balance_holds_unit_price_positive"),
        sa.CheckConstraint("engine_price_usd > 0", name="ck_balance_holds_engine_price_positive"),
        sa.CheckConstraint("price_usd >= 0", name="ck_balance_holds_price_nonnegative"),
        sa.CheckConstraint("charged_usd >= 0", name="ck_balance_holds_charged_nonnegative"),
        sa.CheckConstraint("held_usd >= 0", name="ck_balance_holds_held_nonnegative"),
        sa.ForeignKeyConstraint(["run_id"], ["runs.id"]),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"]),
        sa.PrimaryKeyConstraint("run_id"),
    )
    op.create_index(
        "ix_balance_holds_workspace_status", "balance_holds", ["workspace_id", "status"]
    )


def _create_balance_hold_allocations_table() -> None:
    op.create_table(
        "balance_hold_allocations",
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("grant_id", sa.Uuid(), nullable=False),
        sa.Column("amount_usd", sa.Numeric(12, 6), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("amount_usd > 0", name="ck_balance_hold_allocations_positive"),
        sa.ForeignKeyConstraint(["grant_id"], ["credit_ledger.id"]),
        sa.ForeignKeyConstraint(["run_id"], ["balance_holds.run_id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("run_id", "grant_id"),
    )
    op.create_index(
        "ix_balance_hold_allocations_grant_id", "balance_hold_allocations", ["grant_id"]
    )


def _create_withdrawal_attempts_table() -> None:
    op.create_table(
        "withdrawal_attempts",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("workspace_id", sa.Uuid(), nullable=False),
        sa.Column("grant_id", sa.Uuid(), nullable=False),
        sa.Column("payment_id", sa.Uuid(), nullable=True),
        sa.Column("retained_used_usd", sa.Numeric(12, 6), server_default="0", nullable=False),
        sa.Column("refund_amount_usd", sa.Numeric(12, 6), server_default="0", nullable=False),
        sa.Column(
            "released_hold_refund_usd", sa.Numeric(12, 6), server_default="0", nullable=False
        ),
        sa.Column("status", _WITHDRAWAL_STATUS_ENUM, server_default="pending", nullable=False),
        sa.Column("failure_reason", sa.String(128), nullable=True),
        sa.Column("retry_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint("retained_used_usd >= 0", name="ck_withdrawal_retained_nonnegative"),
        sa.CheckConstraint("refund_amount_usd >= 0", name="ck_withdrawal_refund_nonnegative"),
        sa.CheckConstraint(
            "released_hold_refund_usd >= 0", name="ck_withdrawal_released_hold_nonnegative"
        ),
        sa.CheckConstraint("retry_count >= 0", name="ck_withdrawal_retry_nonnegative"),
        sa.ForeignKeyConstraint(["grant_id"], ["credit_ledger.id"]),
        sa.ForeignKeyConstraint(["payment_id"], ["payments.id"]),
        sa.ForeignKeyConstraint(["workspace_id"], ["workspaces.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "uq_withdrawal_attempts_grant", "withdrawal_attempts", ["grant_id"], unique=True
    )
    op.create_index(
        "ix_withdrawal_attempts_workspace_status",
        "withdrawal_attempts",
        ["workspace_id", "status"],
    )


def _refuse_if_rows_need_this_schema() -> None:
    remaining = op.get_bind().scalar(
        sa.text(
            "SELECT (SELECT count(*) FROM credit_ledger WHERE kind::text NOT IN "
            "('top_up', 'usage_debit', 'adjustment')) + (SELECT count(*) FROM (SELECT 1 FROM "
            "credit_ledger WHERE usage_event_id IS NOT NULL GROUP BY usage_event_id "
            "HAVING count(*) > 1) AS split)"
        )
    )
    if remaining:
        raise RuntimeError(
            "Cannot downgrade 20270102_0083: credit_ledger has rows of the new kinds or debits "
            "split across grants"
        )


def _restore_old_ledger_kind() -> None:
    # The old CHECKs compare with the old type, so they leave before the swap and come back after.
    for name in _OLD_KIND_CHECKS:
        op.drop_constraint(name, "credit_ledger", type_="check")
    op.execute("ALTER TYPE ledger_kind RENAME TO ledger_kind_old")
    op.execute("CREATE TYPE ledger_kind AS ENUM ('top_up', 'usage_debit', 'adjustment')")
    op.execute(
        "ALTER TABLE credit_ledger ALTER COLUMN kind TYPE ledger_kind USING kind::text::ledger_kind"
    )
    op.execute("DROP TYPE ledger_kind_old")
    for name, condition in _OLD_KIND_CHECKS.items():
        op.create_check_constraint(name, "credit_ledger", condition)


def upgrade() -> None:
    _extend_credit_ledger_columns_and_indexes()
    _add_credit_ledger_checks()
    _create_balance_holds_table()
    _create_balance_hold_allocations_table()
    _create_withdrawal_attempts_table()


def downgrade() -> None:
    _refuse_if_rows_need_this_schema()

    op.drop_index("ix_withdrawal_attempts_workspace_status", table_name="withdrawal_attempts")
    op.drop_index("uq_withdrawal_attempts_grant", table_name="withdrawal_attempts")
    op.drop_table("withdrawal_attempts")
    _WITHDRAWAL_STATUS_ENUM.drop(op.get_bind(), checkfirst=True)

    op.drop_index("ix_balance_hold_allocations_grant_id", table_name="balance_hold_allocations")
    op.drop_table("balance_hold_allocations")

    op.drop_index("ix_balance_holds_workspace_status", table_name="balance_holds")
    op.drop_table("balance_holds")
    _HOLD_STATUS_ENUM.drop(op.get_bind(), checkfirst=True)

    for name, _ in reversed(_NEW_LEDGER_CHECKS):
        op.drop_constraint(name, "credit_ledger", type_="check")

    op.drop_index("ix_credit_ledger_grant_id", table_name="credit_ledger")
    op.drop_index("ix_credit_ledger_run_id", table_name="credit_ledger")
    op.drop_index("ix_credit_ledger_workspace_created", table_name="credit_ledger")
    op.drop_index("uq_credit_ledger_idempotency_key", table_name="credit_ledger")
    op.drop_index("uq_credit_ledger_usage_event_grant", table_name="credit_ledger")
    op.create_index(
        "uq_credit_ledger_usage_event",
        "credit_ledger",
        ["usage_event_id"],
        unique=True,
        postgresql_where=sa.text("usage_event_id IS NOT NULL"),
    )
    op.drop_constraint("fk_credit_ledger_grant_id", "credit_ledger", type_="foreignkey")
    op.drop_constraint("fk_credit_ledger_run_id", "credit_ledger", type_="foreignkey")
    op.drop_column("credit_ledger", "idempotency_key")
    op.drop_column("credit_ledger", "expires_at")
    op.drop_column("credit_ledger", "grant_id")
    op.drop_column("credit_ledger", "run_id")

    _restore_old_ledger_kind()
