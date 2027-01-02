"""DTOs, ports, and per-workspace maintenance use cases for billing ledger (#371 Part 1)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from app.common.application.unit_of_work import UnitOfWork
from app.modules.billing.domain.ledger import (
    BalanceHoldStatus,
    LedgerKind,
    WithdrawalAttemptStatus,
)
from app.modules.billing.domain.pricing import ZERO, PlanTier, quantize_money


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


class BillingMaintenanceUnitOfWork(UnitOfWork, Protocol):
    async def expire_workspace_grants(
        self, workspace_id: UUID, *, now: datetime
    ) -> ExpiryResult: ...

    async def release_workspace_active_holds(self, workspace_id: UUID, *, now: datetime) -> int: ...


class BillingMaintenanceCandidatesPort(Protocol):
    async def list_workspaces_with_expired_grants(self, *, now: datetime) -> tuple[UUID, ...]: ...

    async def list_workspaces_with_active_holds(self) -> tuple[UUID, ...]: ...


async def expire_grants(
    candidates: BillingMaintenanceCandidatesPort,
    uow_factory: Callable[[], BillingMaintenanceUnitOfWork],
    *,
    now: datetime | None = None,
) -> ExpiryResult:
    """Expire free grant remainders using one short transaction per workspace (§5, §10.6)."""
    ts = now or datetime.now(UTC)
    expired_count = 0
    expired_total = ZERO
    for workspace_id in await candidates.list_workspaces_with_expired_grants(now=ts):
        async with uow_factory() as uow:
            result = await uow.expire_workspace_grants(workspace_id, now=ts)
            await uow.commit()
        expired_count += result.expired_grants
        expired_total = quantize_money(expired_total + result.expired_usd)
    return ExpiryResult(expired_grants=expired_count, expired_usd=expired_total)


async def release_active_holds_for_disabled_flag(
    candidates: BillingMaintenanceCandidatesPort,
    uow_factory: Callable[[], BillingMaintenanceUnitOfWork],
    *,
    now: datetime | None = None,
) -> int:
    """Release active holds when enforcement turns off, one transaction per workspace (§16)."""
    ts = now or datetime.now(UTC)
    released = 0
    for workspace_id in await candidates.list_workspaces_with_active_holds():
        async with uow_factory() as uow:
            released += await uow.release_workspace_active_holds(workspace_id, now=ts)
            await uow.commit()
    return released
