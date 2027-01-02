"""SQLAlchemy 2 persistence models for billing, credit ledger, holds, and withdrawals (#371).

Their table and column names are the stable persistence contract used by Alembic.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import (
    TEXT,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.common.infrastructure.db.base import Base
from app.common.infrastructure.db.columns import pg_enum, timestamp_column
from app.common.infrastructure.db.enums import (
    BalanceHoldStatus,
    LedgerKind,
    PaymentStatus,
    WithdrawalAttemptStatus,
)


class Payment(Base):
    __tablename__ = "payments"
    __table_args__ = (
        Index(
            "uq_payments_provider_checkout",
            "provider",
            "provider_checkout_id",
            unique=True,
            postgresql_where=text("provider_checkout_id IS NOT NULL"),
        ),
        Index(
            "uq_payments_provider_payment",
            "provider",
            "provider_payment_id",
            unique=True,
            postgresql_where=text("provider_payment_id IS NOT NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id"), nullable=False)
    provider: Mapped[str] = mapped_column(String(50), nullable=False)
    provider_checkout_id: Mapped[str | None] = mapped_column(String(255))
    provider_payment_id: Mapped[str | None] = mapped_column(String(255))
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    status: Mapped[PaymentStatus] = mapped_column(
        pg_enum(PaymentStatus, "payment_status"),
        nullable=False,
        server_default=PaymentStatus.PENDING.value,
    )
    created_at: Mapped[datetime] = timestamp_column()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CreditLedger(Base):
    __tablename__ = "credit_ledger"
    __table_args__ = (
        Index(
            "uq_credit_ledger_usage_event_grant",
            "usage_event_id",
            "grant_id",
            "kind",
            unique=True,
            postgresql_where=text("usage_event_id IS NOT NULL"),
        ),
        Index(
            "uq_credit_ledger_payment",
            "payment_id",
            unique=True,
            postgresql_where=text("payment_id IS NOT NULL"),
        ),
        Index(
            "uq_credit_ledger_idempotency_key",
            "idempotency_key",
            unique=True,
            postgresql_where=text("idempotency_key IS NOT NULL"),
        ),
        Index("ix_credit_ledger_workspace_created", "workspace_id", "created_at"),
        Index(
            "ix_credit_ledger_run_id",
            "run_id",
            postgresql_where=text("run_id IS NOT NULL"),
        ),
        Index(
            "ix_credit_ledger_grant_id",
            "grant_id",
            postgresql_where=text("grant_id IS NOT NULL"),
        ),
        CheckConstraint("amount_usd <> 0", name="ck_credit_ledger_nonzero"),
        CheckConstraint(
            "kind != 'top_up' OR (amount_usd > 0 AND payment_id IS NOT NULL)",
            name="ck_credit_ledger_top_up",
        ),
        CheckConstraint(
            "kind != 'usage_debit' OR (amount_usd < 0 AND usage_event_id IS NOT NULL)",
            name="ck_credit_ledger_usage_debit",
        ),
        CheckConstraint(
            "kind::text != 'subscription_grant' OR (amount_usd > 0 AND expires_at IS NOT NULL)",
            name="ck_credit_ledger_subscription_grant",
        ),
        CheckConstraint(
            "kind::text != 'promo' OR (amount_usd > 0 AND expires_at IS NOT NULL)",
            name="ck_credit_ledger_promo",
        ),
        CheckConstraint(
            "kind::text != 'run_settlement' OR (amount_usd < 0 AND run_id IS NOT NULL "
            "AND grant_id IS NOT NULL)",
            name="ck_credit_ledger_run_settlement",
        ),
        CheckConstraint(
            "kind::text != 'expiry' OR (amount_usd < 0 AND grant_id IS NOT NULL)",
            name="ck_credit_ledger_expiry",
        ),
        CheckConstraint(
            "kind::text != 'refund' OR (amount_usd < 0 AND grant_id IS NOT NULL)",
            name="ck_credit_ledger_refund",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id"), nullable=False)
    kind: Mapped[LedgerKind] = mapped_column(pg_enum(LedgerKind, "ledger_kind"), nullable=False)
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    usage_event_id: Mapped[UUID | None] = mapped_column(ForeignKey("usage_events.id"))
    payment_id: Mapped[UUID | None] = mapped_column(ForeignKey("payments.id"))
    run_id: Mapped[UUID | None] = mapped_column(ForeignKey("runs.id"))
    grant_id: Mapped[UUID | None] = mapped_column(ForeignKey("credit_ledger.id"))
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    idempotency_key: Mapped[str | None] = mapped_column(String(255))
    reason: Mapped[str | None] = mapped_column(TEXT)
    created_at: Mapped[datetime] = timestamp_column()


class BalanceHold(Base):
    __tablename__ = "balance_holds"
    __table_args__ = (
        Index("ix_balance_holds_workspace_status", "workspace_id", "status"),
        CheckConstraint("multiplier >= 1", name="ck_balance_holds_multiplier_positive"),
        CheckConstraint("unit_price_usd > 0", name="ck_balance_holds_unit_price_positive"),
        CheckConstraint("engine_price_usd > 0", name="ck_balance_holds_engine_price_positive"),
        CheckConstraint("price_usd >= 0", name="ck_balance_holds_price_nonnegative"),
        CheckConstraint("charged_usd >= 0", name="ck_balance_holds_charged_nonnegative"),
        CheckConstraint("held_usd >= 0", name="ck_balance_holds_held_nonnegative"),
    )

    run_id: Mapped[UUID] = mapped_column(ForeignKey("runs.id"), primary_key=True)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id"), nullable=False)
    plan_tier: Mapped[str] = mapped_column(String(32), nullable=False)
    engine: Mapped[str] = mapped_column(String(16), nullable=False)
    unit_price_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    engine_price_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    multiplier: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    price_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    charged_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False, server_default="0")
    held_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    price_fixed: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="false")
    status: Mapped[BalanceHoldStatus] = mapped_column(
        pg_enum(BalanceHoldStatus, "balance_hold_status"),
        nullable=False,
        server_default=BalanceHoldStatus.ACTIVE.value,
    )
    created_at: Mapped[datetime] = timestamp_column()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class BalanceHoldAllocation(Base):
    __tablename__ = "balance_hold_allocations"
    __table_args__ = (
        CheckConstraint("amount_usd > 0", name="ck_balance_hold_allocations_positive"),
        Index("ix_balance_hold_allocations_grant_id", "grant_id"),
    )

    run_id: Mapped[UUID] = mapped_column(
        ForeignKey("balance_holds.run_id", ondelete="CASCADE"), primary_key=True
    )
    grant_id: Mapped[UUID] = mapped_column(ForeignKey("credit_ledger.id"), primary_key=True)
    amount_usd: Mapped[Decimal] = mapped_column(Numeric(12, 6), nullable=False)
    created_at: Mapped[datetime] = timestamp_column()


class WithdrawalAttempt(Base):
    __tablename__ = "withdrawal_attempts"
    __table_args__ = (
        Index("uq_withdrawal_attempts_grant", "grant_id", unique=True),
        Index("ix_withdrawal_attempts_workspace_status", "workspace_id", "status"),
        CheckConstraint("retained_used_usd >= 0", name="ck_withdrawal_retained_nonnegative"),
        CheckConstraint("refund_amount_usd >= 0", name="ck_withdrawal_refund_nonnegative"),
        CheckConstraint(
            "released_hold_refund_usd >= 0", name="ck_withdrawal_released_hold_nonnegative"
        ),
        CheckConstraint("retry_count >= 0", name="ck_withdrawal_retry_nonnegative"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    workspace_id: Mapped[UUID] = mapped_column(ForeignKey("workspaces.id"), nullable=False)
    grant_id: Mapped[UUID] = mapped_column(ForeignKey("credit_ledger.id"), nullable=False)
    payment_id: Mapped[UUID | None] = mapped_column(ForeignKey("payments.id"))
    retained_used_usd: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), nullable=False, server_default="0"
    )
    refund_amount_usd: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), nullable=False, server_default="0"
    )
    released_hold_refund_usd: Mapped[Decimal] = mapped_column(
        Numeric(12, 6), nullable=False, server_default="0"
    )
    status: Mapped[WithdrawalAttemptStatus] = mapped_column(
        pg_enum(WithdrawalAttemptStatus, "withdrawal_attempt_status"),
        nullable=False,
        server_default=WithdrawalAttemptStatus.PENDING.value,
    )
    failure_reason: Mapped[str | None] = mapped_column(String(128))
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = timestamp_column()
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )
