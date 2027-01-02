"""DTOs and ports for workspace billing ledger, holds, jobs, and read API (#371 Part 1)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from app.common.infrastructure.db.enums import (
    BalanceHoldStatus,
    LedgerKind,
    WithdrawalAttemptStatus,
)
from app.modules.billing.domain.pricing import PlanTier


@dataclass(frozen=True)
class HoldView:
    run_id: UUID
    workspace_id: UUID
    plan_tier: PlanTier
    engine: str
    unit_price_usd: Decimal
    engine_price_usd: Decimal
    multiplier: int
    price_usd: Decimal
    charged_usd: Decimal
    held_usd: Decimal
    price_fixed: bool
    status: BalanceHoldStatus


@dataclass(frozen=True)
class BalanceView:
    workspace_id: UUID
    balance_usd: Decimal
    debt_usd: Decimal
    held_usd: Decimal
    available_fast_usd: Decimal
    available_deep_usd: Decimal


@dataclass(frozen=True)
class LedgerEntryView:
    id: UUID
    workspace_id: UUID
    kind: LedgerKind
    amount_usd: Decimal
    run_id: UUID | None
    grant_id: UUID | None
    usage_event_id: UUID | None
    payment_id: UUID | None
    reason: str | None
    expires_at: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class WorkspaceChargeDay:
    day: date
    charged_usd: Decimal


@dataclass(frozen=True)
class WorkspaceChargeSummary:
    workspace_id: UUID
    since: datetime
    until: datetime
    total_charged_usd: Decimal
    days: tuple[WorkspaceChargeDay, ...]


@dataclass(frozen=True)
class WithdrawalAttemptView:
    id: UUID
    workspace_id: UUID
    grant_id: UUID
    payment_id: UUID | None
    retained_used_usd: Decimal
    refund_amount_usd: Decimal
    released_hold_refund_usd: Decimal
    status: WithdrawalAttemptStatus
    failure_reason: str | None
    retry_count: int
    next_retry_at: datetime | None


@dataclass(frozen=True)
class CatchUpResult:
    inspected_runs: int
    settled_runs: int


@dataclass(frozen=True)
class ExpiryResult:
    expired_grants: int
    expired_usd: Decimal


class BillingLedgerReadPort(Protocol):
    async def get_balance(self, workspace_id: UUID, *, now: datetime) -> BalanceView: ...

    async def list_ledger_entries(
        self, workspace_id: UUID, *, limit: int = 50, offset: int = 0
    ) -> tuple[LedgerEntryView, ...]: ...

    async def get_workspace_charge_summary(
        self, workspace_id: UUID, *, since: datetime, until: datetime
    ) -> WorkspaceChargeSummary: ...
