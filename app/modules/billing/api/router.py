"""Read-only workspace billing routes: balance, ledger history, and charge summary (#371)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AwareDatetime

from app.bootstrap.billing import billing_enforcement_enabled, get_billing_ledger_reader
from app.bootstrap.portal_auth import get_auth_scope
from app.modules.auth.application.scope import AuthScope
from app.modules.billing.application.service import BillingLedgerReadPort
from app.modules.reviews.api.dtos import ApiDto, UtcDatetime

router = APIRouter(
    prefix="/api/workspaces/{workspace_id}",
    tags=["billing"],
    dependencies=[Depends(get_auth_scope)],
)


class WorkspaceBalanceDto(ApiDto):
    workspace_id: UUID
    billing_enforcement: bool
    balance_usd: str
    debt_usd: str
    held_usd: str
    available_fast_usd: str
    available_deep_usd: str


class LedgerEntryDto(ApiDto):
    id: UUID
    workspace_id: UUID
    kind: str
    amount_usd: str
    run_id: UUID | None
    grant_id: UUID | None
    usage_event_id: UUID | None
    payment_id: UUID | None
    reason: str | None
    expires_at: UtcDatetime | None
    created_at: UtcDatetime


class LedgerPageDto(ApiDto):
    items: list[LedgerEntryDto]
    limit: int
    offset: int


class WorkspaceChargeDayDto(ApiDto):
    day: date
    charged_usd: str


class WorkspaceChargeSummaryDto(ApiDto):
    workspace_id: UUID
    since: UtcDatetime
    until: UtcDatetime
    total_charged_usd: str
    days: list[WorkspaceChargeDayDto]


def _require_workspace(workspace_id: UUID, scope: AuthScope) -> None:
    if workspace_id not in scope.workspace_ids:
        raise HTTPException(status_code=404, detail="workspace not found")


@router.get("/balance", response_model=WorkspaceBalanceDto)
async def get_workspace_balance(
    workspace_id: UUID,
    scope: Annotated[AuthScope, Depends(get_auth_scope)],
    reader: Annotated[BillingLedgerReadPort, Depends(get_billing_ledger_reader)],
) -> WorkspaceBalanceDto:
    _require_workspace(workspace_id, scope)
    view = await reader.get_balance(workspace_id, now=datetime.now(UTC))
    return WorkspaceBalanceDto(
        workspace_id=view.workspace_id,
        billing_enforcement=billing_enforcement_enabled(),
        balance_usd=f"{view.balance_usd:.6f}",
        debt_usd=f"{view.debt_usd:.6f}",
        held_usd=f"{view.held_usd:.6f}",
        available_fast_usd=f"{view.available_fast_usd:.6f}",
        available_deep_usd=f"{view.available_deep_usd:.6f}",
    )


@router.get("/ledger", response_model=LedgerPageDto)
async def get_workspace_ledger(
    workspace_id: UUID,
    scope: Annotated[AuthScope, Depends(get_auth_scope)],
    reader: Annotated[BillingLedgerReadPort, Depends(get_billing_ledger_reader)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> LedgerPageDto:
    _require_workspace(workspace_id, scope)
    entries = await reader.list_ledger_entries(workspace_id, limit=limit, offset=offset)
    return LedgerPageDto(
        items=[
            LedgerEntryDto(
                id=item.id,
                workspace_id=item.workspace_id,
                kind=item.kind.value,
                amount_usd=f"{item.amount_usd:.6f}",
                run_id=item.run_id,
                grant_id=item.grant_id,
                usage_event_id=item.usage_event_id,
                payment_id=item.payment_id,
                reason=item.reason,
                expires_at=item.expires_at,
                created_at=item.created_at,
            )
            for item in entries
        ],
        limit=limit,
        offset=offset,
    )


@router.get("/billing/summary", response_model=WorkspaceChargeSummaryDto)
async def get_workspace_billing_summary(
    workspace_id: UUID,
    scope: Annotated[AuthScope, Depends(get_auth_scope)],
    reader: Annotated[BillingLedgerReadPort, Depends(get_billing_ledger_reader)],
    since: Annotated[AwareDatetime | None, Query()] = None,
    until: Annotated[AwareDatetime | None, Query()] = None,
) -> WorkspaceChargeSummaryDto:
    _require_workspace(workspace_id, scope)
    end = until if until is not None else datetime.now(UTC)
    start = since if since is not None else end - timedelta(days=30)
    if start >= end:
        raise HTTPException(status_code=422, detail="since must be earlier than until")
    summary = await reader.get_workspace_charge_summary(workspace_id, since=start, until=end)
    return WorkspaceChargeSummaryDto(
        workspace_id=summary.workspace_id,
        since=summary.since,
        until=summary.until,
        total_charged_usd=f"{summary.total_charged_usd:.6f}",
        days=[
            WorkspaceChargeDayDto(day=item.day, charged_usd=f"{item.charged_usd:.6f}")
            for item in summary.days
        ],
    )
