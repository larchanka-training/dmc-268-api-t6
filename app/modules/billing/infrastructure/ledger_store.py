"""PostgreSQL billing ledger store and single write point (ADR 0002 §3.3, §5, §10.6, §11.3).

Every mutation acquires a row-level lock on ``workspaces`` so concurrent claims, gate-2
updates, debits, settlements, debt payoffs, and hourly expirations serialize with zero
overdraft and zero lost writes.

Only ``record_call_debit`` and ``settle_run`` open and commit their own short
transactions (the narrow exception in ADR 0002 §3.3). All other write methods accept an
``AsyncSession`` from the caller's use case and only call ``flush()``.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import TracebackType
from typing import Literal, Self, cast
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.infrastructure.db.enums import BalanceHoldStatus as DbBalanceHoldStatus
from app.common.infrastructure.db.enums import LedgerKind as DbLedgerKind
from app.common.infrastructure.db.enums import WithdrawalAttemptStatus as DbWithdrawalAttemptStatus
from app.modules.analytics.infrastructure.models import UsageEvent
from app.modules.billing.application.service import (
    BalanceView,
    CatchUpResult,
    ExpiryResult,
    HoldView,
    LedgerEntryView,
    WithdrawalAttemptView,
    WorkspaceChargeDay,
    WorkspaceChargeSummary,
)
from app.modules.billing.domain.ledger import (
    DEBT_PAYOFF_ELIGIBLE_KINDS,
    GRANT_KINDS,
    SOURCE_PRIORITY,
    BalanceHoldStatus,
    GrantSnapshot,
    LedgerKind,
    WithdrawalAttemptStatus,
    allocate_amount,
    allocate_debt_payoff,
    available_balance_for_engine,
    expired_grant_debt_adjustment,
    workspace_debt,
)
from app.modules.billing.domain.pricing import (
    ZERO,
    PlanTier,
    call_debit_amount,
    engine_price,
    pr_multiplier,
    quantize_money,
    run_price,
    unit_price,
)
from app.modules.billing.infrastructure.models import (
    BalanceHold,
    BalanceHoldAllocation,
    CreditLedger,
    WithdrawalAttempt,
)
from app.modules.reviews.infrastructure.models import Run
from app.modules.workspaces.infrastructure.models import Workspace

RunSettlementOutcome = Literal["succeeded", "failed", "cancelled", "skipped"]

_CHARGE_DB_KINDS = (DbLedgerKind.USAGE_DEBIT, DbLedgerKind.RUN_SETTLEMENT)
_GRANT_DB_KINDS = tuple(DbLedgerKind(k.value) for k in GRANT_KINDS)
_REVERSAL_REASON_FAILED = "run_failed_reversal"
_REVERSAL_REASON_FALLBACK = "engine_fallback"
_REASON_DISPUTE = "dispute"
_REASON_DISPUTE_WON = "dispute_won"
_REASON_EXPIRED_OFFSET = "expired_grant_offset"
_REASON_DEBT_SETTLEMENT = "debt_settlement"
_REASON_EXPIRY = "grant_expiry"
_REASON_REFUND_FAILED = "refund_failed_reversal"
_FAR_FUTURE = datetime.max.replace(tzinfo=UTC)
_FREEZING_WITHDRAWAL_STATUSES = (
    DbWithdrawalAttemptStatus.PENDING,
    DbWithdrawalAttemptStatus.REFUND_FAILED,
    DbWithdrawalAttemptStatus.MANUAL_PAYOUT_REQUIRED,
    DbWithdrawalAttemptStatus.SUCCEEDED,
    DbWithdrawalAttemptStatus.CLOSED_NO_REFUND,
)


@dataclass(frozen=True)
class _LedgerRowSpec:
    workspace_id: UUID
    kind: LedgerKind
    amount_usd: Decimal
    idempotency_key: str
    run_id: UUID | None = None
    grant_id: UUID | None = None
    usage_event_id: UUID | None = None
    payment_id: UUID | None = None
    expires_at: datetime | None = None
    reason: str | None = None
    created_at: datetime | None = None
    row_id: UUID | None = None


def _hold_view(row: BalanceHold) -> HoldView:
    return HoldView(
        run_id=row.run_id,
        workspace_id=row.workspace_id,
        plan_tier=PlanTier(row.plan_tier),
        engine=row.engine,
        unit_price_usd=quantize_money(row.unit_price_usd),
        engine_price_usd=quantize_money(row.engine_price_usd),
        multiplier=row.multiplier,
        price_usd=quantize_money(row.price_usd),
        charged_usd=quantize_money(row.charged_usd),
        held_usd=quantize_money(row.held_usd),
        price_fixed=row.price_fixed,
        status=BalanceHoldStatus(row.status.value),
    )


def _entry_view(row: CreditLedger) -> LedgerEntryView:
    return LedgerEntryView(
        id=row.id,
        workspace_id=row.workspace_id,
        kind=LedgerKind(row.kind.value),
        amount_usd=quantize_money(row.amount_usd),
        run_id=row.run_id,
        grant_id=row.grant_id,
        usage_event_id=row.usage_event_id,
        payment_id=row.payment_id,
        reason=row.reason,
        expires_at=row.expires_at,
        created_at=row.created_at,
    )


def _withdrawal_view(row: WithdrawalAttempt) -> WithdrawalAttemptView:
    return WithdrawalAttemptView(
        id=row.id,
        workspace_id=row.workspace_id,
        grant_id=row.grant_id,
        payment_id=row.payment_id,
        retained_used_usd=quantize_money(row.retained_used_usd),
        refund_amount_usd=quantize_money(row.refund_amount_usd),
        released_hold_refund_usd=quantize_money(row.released_hold_refund_usd),
        status=WithdrawalAttemptStatus(row.status.value),
        failure_reason=row.failure_reason,
        retry_count=row.retry_count,
        next_retry_at=row.next_retry_at,
    )


async def _lock_workspace(session: AsyncSession, workspace_id: UUID) -> None:
    found = await session.scalar(
        select(Workspace.id).where(Workspace.id == workspace_id).with_for_update()
    )
    if found is None:
        raise ValueError(f"Unknown workspace: {workspace_id}")


async def _insert_ledger_idempotent(session: AsyncSession, entry: _LedgerRowSpec) -> UUID | None:
    """Insert one non-zero row guarded by ``idempotency_key``; returns id if inserted."""
    quantized = quantize_money(entry.amount_usd)
    if quantized == ZERO:
        return None
    values: dict[str, object] = {
        "id": entry.row_id or uuid4(),
        "workspace_id": entry.workspace_id,
        "kind": DbLedgerKind(entry.kind.value),
        "amount_usd": quantized,
        "idempotency_key": entry.idempotency_key,
        "run_id": entry.run_id,
        "grant_id": entry.grant_id,
        "usage_event_id": entry.usage_event_id,
        "payment_id": entry.payment_id,
        "expires_at": entry.expires_at,
        "reason": entry.reason,
    }
    if entry.created_at is not None:
        values["created_at"] = entry.created_at
    stmt = (
        pg_insert(CreditLedger)
        .values(**values)
        .on_conflict_do_nothing(
            index_elements=[CreditLedger.idempotency_key],
            index_where=CreditLedger.idempotency_key.is_not(None),
        )
        .returning(CreditLedger.id)
    )
    return cast(UUID | None, await session.scalar(stmt))


async def _load_grant_deltas(session: AsyncSession, grant_ids: list[UUID]) -> dict[UUID, Decimal]:
    rows = (
        await session.execute(
            select(
                CreditLedger.grant_id,
                func.coalesce(func.sum(CreditLedger.amount_usd), 0),
            )
            .where(CreditLedger.grant_id.in_(grant_ids))
            .group_by(CreditLedger.grant_id)
        )
    ).all()
    return {gid: quantize_money(Decimal(str(total or 0))) for gid, total in rows}


async def _load_hold_totals(
    session: AsyncSession,
    workspace_id: UUID,
    grant_ids: list[UUID],
    exclude_run_id: UUID | None,
) -> tuple[dict[UUID, Decimal], dict[UUID, Decimal]]:
    alloc_rows = (
        await session.execute(
            select(
                BalanceHoldAllocation.grant_id,
                BalanceHoldAllocation.run_id,
                BalanceHoldAllocation.amount_usd,
            )
            .join(BalanceHold, BalanceHold.run_id == BalanceHoldAllocation.run_id)
            .where(
                BalanceHold.workspace_id == workspace_id,
                BalanceHold.status == DbBalanceHoldStatus.ACTIVE,
                BalanceHoldAllocation.grant_id.in_(grant_ids),
            )
        )
    ).all()
    held_others: dict[UUID, Decimal] = defaultdict(lambda: ZERO)
    held_self: dict[UUID, Decimal] = defaultdict(lambda: ZERO)
    for gid, rid, amount in alloc_rows:
        amt = quantize_money(Decimal(str(amount)))
        if exclude_run_id is not None and rid == exclude_run_id:
            held_self[gid] = quantize_money(held_self[gid] + amt)
        else:
            held_others[gid] = quantize_money(held_others[gid] + amt)
    return held_others, held_self


async def _load_frozen_grant_ids(
    session: AsyncSession, workspace_id: UUID, grant_ids: list[UUID]
) -> set[UUID]:
    return set(
        (
            await session.scalars(
                select(WithdrawalAttempt.grant_id).where(
                    WithdrawalAttempt.workspace_id == workspace_id,
                    WithdrawalAttempt.grant_id.in_(grant_ids),
                    WithdrawalAttempt.status.in_(_FREEZING_WITHDRAWAL_STATUSES),
                )
            )
        ).all()
    )


async def _load_grant_snapshots(
    session: AsyncSession,
    workspace_id: UUID,
    *,
    exclude_run_id: UUID | None = None,
) -> list[GrantSnapshot]:
    grant_rows = (
        await session.scalars(
            select(CreditLedger).where(
                CreditLedger.workspace_id == workspace_id,
                CreditLedger.kind.in_(_GRANT_DB_KINDS),
            )
        )
    ).all()
    if not grant_rows:
        return []
    grant_ids = [row.id for row in grant_rows]
    deltas = await _load_grant_deltas(session, grant_ids)
    held_others, held_self = await _load_hold_totals(
        session, workspace_id, grant_ids, exclude_run_id
    )
    frozen_ids = await _load_frozen_grant_ids(session, workspace_id, grant_ids)
    return [
        GrantSnapshot(
            grant_id=row.id,
            kind=LedgerKind(row.kind.value),
            amount_usd=quantize_money(row.amount_usd),
            balance_usd=quantize_money(row.amount_usd + deltas.get(row.id, ZERO)),
            expires_at=row.expires_at,
            created_at=row.created_at,
            held_by_others_usd=held_others[row.id],
            held_by_self_usd=held_self[row.id],
            withdrawal_frozen=row.id in frozen_ids,
        )
        for row in grant_rows
    ]


async def _replace_hold_allocations(
    session: AsyncSession,
    *,
    run_id: UUID,
    allocations: tuple[tuple[UUID, Decimal], ...],
    now: datetime,
) -> None:
    existing = (
        await session.scalars(
            select(BalanceHoldAllocation).where(BalanceHoldAllocation.run_id == run_id)
        )
    ).all()
    for row in existing:
        await session.delete(row)
    await session.flush()
    for grant_id, amount in allocations:
        if amount > ZERO:
            session.add(
                BalanceHoldAllocation(
                    run_id=run_id,
                    grant_id=grant_id,
                    amount_usd=quantize_money(amount),
                    created_at=now,
                )
            )


async def _run_net_by_grant(session: AsyncSession, run_id: UUID) -> dict[UUID, Decimal]:
    rows = (
        await session.execute(
            select(
                CreditLedger.grant_id,
                func.coalesce(func.sum(CreditLedger.amount_usd), 0),
            )
            .where(CreditLedger.run_id == run_id, CreditLedger.grant_id.is_not(None))
            .group_by(CreditLedger.grant_id)
        )
    ).all()
    return {
        gid: quantize_money(Decimal(str(total or 0)))
        for gid, total in rows
        if gid is not None and quantize_money(Decimal(str(total or 0))) < ZERO
    }


async def _burn_expired_grant_balance(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    grant_id: UUID,
    amount_usd: Decimal,
    idempotency_key: str,
    now: datetime,
) -> None:
    expires_at = await session.scalar(
        select(CreditLedger.expires_at).where(CreditLedger.id == grant_id)
    )
    if expires_at is None or expires_at > now:
        return
    balance = await session.scalar(
        select(func.sum(CreditLedger.amount_usd)).where(
            (CreditLedger.id == grant_id) | (CreditLedger.grant_id == grant_id)
        )
    )
    burn = min(amount_usd, max(ZERO, Decimal(str(balance or 0))))
    if burn > ZERO:
        await _insert_ledger_idempotent(
            session,
            _LedgerRowSpec(
                workspace_id=workspace_id,
                kind=LedgerKind.EXPIRY,
                amount_usd=-burn,
                grant_id=grant_id,
                reason=_REASON_EXPIRY,
                idempotency_key=f"expiry_after_reversal:{idempotency_key}",
                created_at=now,
            ),
        )


async def _refund_grant_amount(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    grant_id: UUID,
    run_id: UUID,
    amount_usd: Decimal,
    reason: str,
    idempotency_key: str,
    now: datetime,
) -> None:
    """Return ``amount_usd`` to ``grant_id``; immediately expire up to positive balance (§5.1)."""
    inserted = await _insert_ledger_idempotent(
        session,
        _LedgerRowSpec(
            workspace_id=workspace_id,
            kind=LedgerKind.ADJUSTMENT,
            amount_usd=amount_usd,
            run_id=run_id,
            grant_id=grant_id,
            reason=reason,
            idempotency_key=idempotency_key,
            created_at=now,
        ),
    )
    if inserted is not None:
        await _burn_expired_grant_balance(
            session,
            workspace_id=workspace_id,
            grant_id=grant_id,
            amount_usd=amount_usd,
            idempotency_key=idempotency_key,
            now=now,
        )


def _grant_row_sort_key(row: CreditLedger) -> tuple[int, datetime, datetime, UUID]:
    return (
        SOURCE_PRIORITY.get(LedgerKind(row.kind.value), 99),
        row.expires_at or _FAR_FUTURE,
        row.created_at,
        row.id,
    )


async def _reverse_excess_into_grants(
    session: AsyncSession,
    *,
    hold: BalanceHold,
    excess_usd: Decimal,
    reason: str,
    key_prefix: str,
    now: datetime,
) -> None:
    """Refund excess charges in exact reverse order of ADR §5 consumption."""
    remaining = quantize_money(excess_usd)
    if remaining <= ZERO:
        return
    net_by_grant = await _run_net_by_grant(session, hold.run_id)
    grants = (
        await session.scalars(select(CreditLedger).where(CreditLedger.id.in_(list(net_by_grant))))
    ).all()
    for grant in sorted(grants, key=_grant_row_sort_key, reverse=True):
        if remaining <= ZERO:
            break
        charged_on_grant = quantize_money(-net_by_grant[grant.id])
        refund = min(charged_on_grant, remaining)
        if refund > ZERO:
            await _refund_grant_amount(
                session,
                workspace_id=hold.workspace_id,
                grant_id=grant.id,
                run_id=hold.run_id,
                amount_usd=refund,
                reason=reason,
                idempotency_key=f"{key_prefix}:{hold.run_id}:{grant.id}",
                now=now,
            )
            remaining = quantize_money(remaining - refund)


async def _release_hold(session: AsyncSession, hold: BalanceHold, *, now: datetime) -> None:
    hold.held_usd = ZERO
    hold.status = DbBalanceHoldStatus.RELEASED
    hold.released_at = now
    await _replace_hold_allocations(session, run_id=hold.run_id, allocations=(), now=now)


async def _grant_event_totals(
    session: AsyncSession, grant_id: UUID
) -> tuple[Decimal, Decimal, Decimal]:
    """Return ``(expired_amount, refunded_or_disputed, offset_amount)`` as positive Decimals."""
    rows = (
        await session.execute(
            select(CreditLedger.kind, CreditLedger.reason, CreditLedger.amount_usd).where(
                CreditLedger.grant_id == grant_id
            )
        )
    ).all()
    expired = ZERO
    refunded_or_disputed = ZERO
    offsets = ZERO
    for kind, reason, amount in rows:
        amt = quantize_money(Decimal(str(amount)))
        if kind == DbLedgerKind.EXPIRY:
            expired = quantize_money(expired - amt)
        elif kind == DbLedgerKind.REFUND or (
            kind == DbLedgerKind.ADJUSTMENT
            and reason in (_REASON_DISPUTE, _REASON_DISPUTE_WON, _REASON_REFUND_FAILED)
        ):
            refunded_or_disputed = quantize_money(refunded_or_disputed - amt)
        elif kind == DbLedgerKind.ADJUSTMENT and reason == _REASON_EXPIRED_OFFSET:
            offsets = quantize_money(offsets + amt)
    return max(ZERO, expired), max(ZERO, refunded_or_disputed), max(ZERO, offsets)


async def _settle_debt_from_grant(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    grant_id: UUID,
    existing_grants: list[GrantSnapshot],
    amount_usd: Decimal,
    kind: LedgerKind,
    now: datetime,
) -> None:
    payoffs = allocate_debt_payoff(existing_grants, amount_usd, incoming_kind=kind)
    for debt_grant_id, payoff in payoffs:
        await _insert_ledger_idempotent(
            session,
            _LedgerRowSpec(
                workspace_id=workspace_id,
                kind=LedgerKind.ADJUSTMENT,
                amount_usd=payoff,
                grant_id=debt_grant_id,
                reason=_REASON_DEBT_SETTLEMENT,
                idempotency_key=f"debt_payoff_in:{grant_id}:{debt_grant_id}",
                created_at=now,
            ),
        )
        await _insert_ledger_idempotent(
            session,
            _LedgerRowSpec(
                workspace_id=workspace_id,
                kind=LedgerKind.ADJUSTMENT,
                amount_usd=-payoff,
                grant_id=grant_id,
                reason=_REASON_DEBT_SETTLEMENT,
                idempotency_key=f"debt_payoff_out:{grant_id}:{debt_grant_id}",
                created_at=now,
            ),
        )


async def _insert_expired_offset(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    grant_id: UUID,
    amount_usd: Decimal,
    idempotency_key: str,
    now: datetime,
) -> None:
    if amount_usd == ZERO:
        return
    await _insert_ledger_idempotent(
        session,
        _LedgerRowSpec(
            workspace_id=workspace_id,
            kind=LedgerKind.ADJUSTMENT,
            amount_usd=amount_usd,
            grant_id=grant_id,
            reason=_REASON_EXPIRED_OFFSET,
            idempotency_key=idempotency_key,
            created_at=now,
        ),
    )


async def _apply_grant_event_with_offset(
    session: AsyncSession,
    *,
    grant_id: UUID,
    kind: LedgerKind,
    amount_usd: Decimal,
    idempotency_key: str,
    reason: str | None,
    now: datetime,
) -> Decimal:
    grant = await session.get(CreditLedger, grant_id)
    if grant is None:
        raise ValueError(f"Unknown grant: {grant_id}")
    await _lock_workspace(session, grant.workspace_id)
    expired, prior, offsets = await _grant_event_totals(session, grant_id)
    is_expired = grant.expires_at is not None and grant.expires_at <= now
    applied, offset = expired_grant_debt_adjustment(
        grant_amount=grant.amount_usd,
        already_refunded_or_disputed=prior,
        expired_amount=expired if is_expired else ZERO,
        already_offset=offsets,
        event_amount=amount_usd,
    )
    if applied <= ZERO:
        return ZERO
    inserted = await _insert_ledger_idempotent(
        session,
        _LedgerRowSpec(
            workspace_id=grant.workspace_id,
            kind=kind,
            amount_usd=-applied,
            grant_id=grant_id,
            reason=reason,
            idempotency_key=idempotency_key,
            created_at=now,
        ),
    )
    if inserted is not None and offset > ZERO:
        await _insert_expired_offset(
            session,
            workspace_id=grant.workspace_id,
            grant_id=grant_id,
            amount_usd=offset,
            idempotency_key=f"expired_offset:{idempotency_key}",
            now=now,
        )
    return applied


async def _call_debit_target(
    session: AsyncSession, hold: BalanceHold, usage_event_id: UUID
) -> Decimal:
    if hold.status != DbBalanceHoldStatus.ACTIVE:
        return ZERO
    already_for_event = await session.scalar(
        select(func.coalesce(func.sum(CreditLedger.amount_usd), 0)).where(
            CreditLedger.usage_event_id == usage_event_id,
            CreditLedger.kind == DbLedgerKind.USAGE_DEBIT,
        )
    )
    if Decimal(str(already_for_event or 0)) != ZERO:
        return ZERO
    target = call_debit_amount(hold.price_usd, hold.charged_usd)
    return quantize_money(min(target, hold.held_usd))


async def _debit_slices_for_call(
    session: AsyncSession,
    *,
    hold: BalanceHold,
    usage_event_id: UUID,
    target: Decimal,
    now: datetime,
) -> Decimal:
    alloc_rows = (
        await session.scalars(
            select(BalanceHoldAllocation).where(BalanceHoldAllocation.run_id == hold.run_id)
        )
    ).all()
    prefer = tuple(row.grant_id for row in alloc_rows)
    grants = await _load_grant_snapshots(session, hold.workspace_id, exclude_run_id=hold.run_id)
    slices = allocate_amount(grants, target, hold.engine, now=now, prefer_grant_ids=prefer)
    debited = ZERO
    for grant_id, amount in slices:
        inserted = await _insert_ledger_idempotent(
            session,
            _LedgerRowSpec(
                workspace_id=hold.workspace_id,
                kind=LedgerKind.USAGE_DEBIT,
                amount_usd=-amount,
                run_id=hold.run_id,
                grant_id=grant_id,
                usage_event_id=usage_event_id,
                idempotency_key=f"call_debit:{hold.run_id}:{usage_event_id}:{grant_id}",
                created_at=now,
            ),
        )
        if inserted is not None:
            debited = quantize_money(debited + amount)
    return debited


async def _insert_dispute_won_rows(
    session: AsyncSession,
    *,
    workspace_id: UUID,
    grant_id: UUID,
    dispute_key: str,
    dispute_amount: Decimal,
    offset_amount: Decimal | None,
    now: datetime,
) -> None:
    await _insert_ledger_idempotent(
        session,
        _LedgerRowSpec(
            workspace_id=workspace_id,
            kind=LedgerKind.ADJUSTMENT,
            amount_usd=-dispute_amount,
            grant_id=grant_id,
            reason=_REASON_DISPUTE_WON,
            idempotency_key=f"dispute_won:{dispute_key}",
            created_at=now,
        ),
    )
    if offset_amount is not None:
        await _insert_expired_offset(
            session,
            workspace_id=workspace_id,
            grant_id=grant_id,
            amount_usd=-offset_amount,
            idempotency_key=f"dispute_won_offset:{dispute_key}",
            now=now,
        )


class SqlAlchemyBillingLedgerStore:
    """Billing ledger persistence, hold engine, catch-up/expiry queries, and read API."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def record_grant(
        self,
        session: AsyncSession,
        *,
        workspace_id: UUID,
        kind: LedgerKind,
        amount_usd: Decimal,
        idempotency_key: str,
        expires_at: datetime | None = None,
        payment_id: UUID | None = None,
        reason: str | None = None,
        created_at: datetime | None = None,
    ) -> UUID | None:
        """Insert a grant and settle existing negative balances (flushes; caller commits)."""
        if kind not in GRANT_KINDS:
            raise ValueError(f"Unsupported grant kind: {kind!r}")
        now = created_at or datetime.now(UTC)
        await _lock_workspace(session, workspace_id)
        existing_grants = await _load_grant_snapshots(session, workspace_id)
        grant_id = await _insert_ledger_idempotent(
            session,
            _LedgerRowSpec(
                workspace_id=workspace_id,
                kind=kind,
                amount_usd=amount_usd,
                payment_id=payment_id,
                expires_at=expires_at,
                reason=reason,
                idempotency_key=idempotency_key,
                created_at=now,
            ),
        )
        if grant_id is None:
            return None
        if kind in DEBT_PAYOFF_ELIGIBLE_KINDS:
            await _settle_debt_from_grant(
                session,
                workspace_id=workspace_id,
                grant_id=grant_id,
                existing_grants=existing_grants,
                amount_usd=amount_usd,
                kind=kind,
                now=now,
            )
        await session.flush()
        return grant_id

    async def acquire_hold(
        self,
        session: AsyncSession,
        *,
        run_id: UUID,
        workspace_id: UUID,
        plan_tier: PlanTier,
        engine: str,
        now: datetime | None = None,
    ) -> HoldView | None:
        """Gate 1: acquire one engine-price hold per run (flushes; caller commits)."""
        ts = now or datetime.now(UTC)
        await _lock_workspace(session, workspace_id)
        existing = await session.get(BalanceHold, run_id)
        if existing is not None:
            return _hold_view(existing)
        u_price = unit_price(plan_tier)
        e_price = engine_price(plan_tier, engine)
        grants = await _load_grant_snapshots(session, workspace_id, exclude_run_id=run_id)
        if available_balance_for_engine(grants, engine, now=ts) < e_price:
            return None
        allocations = allocate_amount(grants, e_price, engine, now=ts)
        if sum((amt for _, amt in allocations), ZERO) < e_price:
            return None
        hold = BalanceHold(
            run_id=run_id,
            workspace_id=workspace_id,
            plan_tier=plan_tier.value,
            engine=engine,
            unit_price_usd=u_price,
            engine_price_usd=e_price,
            multiplier=1,
            price_usd=e_price,
            charged_usd=ZERO,
            held_usd=e_price,
            price_fixed=False,
            status=DbBalanceHoldStatus.ACTIVE,
            created_at=ts,
            updated_at=ts,
        )
        session.add(hold)
        await session.flush()
        await _replace_hold_allocations(session, run_id=run_id, allocations=allocations, now=ts)
        await session.flush()
        return _hold_view(hold)

    async def fix_run_price_and_update_hold(
        self,
        session: AsyncSession,
        *,
        run_id: UUID,
        allowed_changed_lines: int,
        calls_model: bool,
        now: datetime | None = None,
    ) -> HoldView | None:
        """Gate 2: fix ``P`` after diff snapshot; return ``None`` if refused (caller commits)."""
        ts = now or datetime.now(UTC)
        workspace_id = await session.scalar(
            select(BalanceHold.workspace_id).where(BalanceHold.run_id == run_id)
        )
        if workspace_id is None:
            raise ValueError(f"Missing hold for run: {run_id}")
        await _lock_workspace(session, workspace_id)
        hold = await session.get(BalanceHold, run_id)
        assert hold is not None
        if hold.price_fixed:
            return _hold_view(hold)
        if hold.status == DbBalanceHoldStatus.RELEASED:
            return None
        tier = PlanTier(hold.plan_tier)
        target_price = run_price(tier, hold.engine, allowed_changed_lines, calls_model=calls_model)
        hold.multiplier = pr_multiplier(allowed_changed_lines) if calls_model else 1
        return await self._apply_target_hold_price(session, hold, target_price, now=ts)

    async def _apply_target_hold_price(
        self,
        session: AsyncSession,
        hold: BalanceHold,
        target_price: Decimal,
        *,
        now: datetime,
    ) -> HoldView | None:
        if target_price == ZERO:
            hold.price_usd = ZERO
            hold.price_fixed = True
            await _release_hold(session, hold, now=now)
            await session.flush()
            return _hold_view(hold)
        grants = await _load_grant_snapshots(session, hold.workspace_id, exclude_run_id=hold.run_id)
        allocations = allocate_amount(grants, target_price, hold.engine, now=now)
        if (
            available_balance_for_engine(grants, hold.engine, now=now) < target_price
            or sum((amt for _, amt in allocations), ZERO) < target_price
        ):
            await _release_hold(session, hold, now=now)
            await session.flush()
            return None
        hold.price_usd = target_price
        hold.held_usd = quantize_money(max(ZERO, target_price - hold.charged_usd))
        hold.price_fixed = True
        await _replace_hold_allocations(
            session, run_id=hold.run_id, allocations=allocations, now=now
        )
        await session.flush()
        return _hold_view(hold)

    async def apply_engine_fallback(
        self,
        session: AsyncSession,
        *,
        run_id: UUID,
        now: datetime | None = None,
    ) -> HoldView | None:
        """Recalculate ``P`` to ``fast`` with the same multiplier (flushes; caller commits)."""
        ts = now or datetime.now(UTC)
        workspace_id = await session.scalar(
            select(BalanceHold.workspace_id).where(BalanceHold.run_id == run_id)
        )
        if workspace_id is None:
            return None
        await _lock_workspace(session, workspace_id)
        hold = await session.get(BalanceHold, run_id)
        assert hold is not None
        if hold.engine == "fast":
            return _hold_view(hold)
        tier = PlanTier(hold.plan_tier)
        new_e_price = engine_price(tier, "fast")
        new_price = quantize_money(new_e_price * hold.multiplier)
        hold.engine = "fast"
        hold.engine_price_usd = new_e_price
        hold.price_usd = new_price
        new_held = quantize_money(max(ZERO, new_price - hold.charged_usd))
        if hold.status == DbBalanceHoldStatus.ACTIVE:
            hold.held_usd = new_held
            grants = await _load_grant_snapshots(session, workspace_id, exclude_run_id=run_id)
            allocs = allocate_amount(grants, new_held, "fast", now=ts)
            await _replace_hold_allocations(session, run_id=run_id, allocations=allocs, now=ts)
        await session.flush()
        return _hold_view(hold)

    async def record_call_debit(
        self,
        *,
        run_id: UUID,
        usage_event_id: UUID,
        now: datetime | None = None,
    ) -> Decimal:
        """Single write point: debit 25% of ``P`` for one LLM call in its own short tx (§3.3)."""
        ts = now or datetime.now(UTC)
        async with self._session_factory.begin() as session:
            workspace_id = await session.scalar(
                select(BalanceHold.workspace_id).where(BalanceHold.run_id == run_id)
            )
            if workspace_id is None:
                return ZERO
            await _lock_workspace(session, workspace_id)
            hold = await session.get(BalanceHold, run_id)
            assert hold is not None
            target = await _call_debit_target(session, hold, usage_event_id)
            if target <= ZERO:
                return ZERO
            debited = await _debit_slices_for_call(
                session, hold=hold, usage_event_id=usage_event_id, target=target, now=ts
            )
            hold.charged_usd = quantize_money(hold.charged_usd + debited)
            hold.held_usd = quantize_money(max(ZERO, hold.price_usd - hold.charged_usd))
            await self._shrink_allocations(session, hold, now=ts)
            return debited

    async def _shrink_allocations(
        self, session: AsyncSession, hold: BalanceHold, *, now: datetime
    ) -> None:
        if hold.held_usd <= ZERO:
            await _replace_hold_allocations(session, run_id=hold.run_id, allocations=(), now=now)
            return
        alloc_rows = (
            await session.scalars(
                select(BalanceHoldAllocation).where(BalanceHoldAllocation.run_id == hold.run_id)
            )
        ).all()
        prefer = tuple(row.grant_id for row in alloc_rows)
        grants = await _load_grant_snapshots(session, hold.workspace_id, exclude_run_id=hold.run_id)
        updated = allocate_amount(
            grants, hold.held_usd, hold.engine, now=now, prefer_grant_ids=prefer
        )
        await _replace_hold_allocations(session, run_id=hold.run_id, allocations=updated, now=now)

    async def settle_run(
        self,
        *,
        run_id: UUID,
        outcome: RunSettlementOutcome,
        now: datetime | None = None,
    ) -> Decimal:
        """Single write point: finalize run debits/reversals/refunds in its own short tx (§3.4)."""
        ts = now or datetime.now(UTC)
        async with self._session_factory.begin() as session:
            workspace_id = await session.scalar(
                select(BalanceHold.workspace_id).where(BalanceHold.run_id == run_id)
            )
            if workspace_id is None:
                return ZERO
            await _lock_workspace(session, workspace_id)
            hold = await session.get(BalanceHold, run_id)
            assert hold is not None
            usage_count = int(
                await session.scalar(
                    select(func.count(UsageEvent.id)).where(UsageEvent.run_id == run_id)
                )
                or 0
            )
            if outcome == "failed" or usage_count == 0:
                await self._reverse_all_for_run(session, hold, now=ts)
            elif outcome == "succeeded":
                await self._settle_succeeded_run(session, hold, now=ts)
            else:
                await self._settle_partial_run(session, hold, now=ts)
            await _release_hold(session, hold, now=ts)
            return quantize_money(hold.charged_usd)

    async def _reverse_all_for_run(
        self, session: AsyncSession, hold: BalanceHold, *, now: datetime
    ) -> None:
        net_by_grant = await _run_net_by_grant(session, hold.run_id)
        for grant_id, net_amount in sorted(net_by_grant.items(), key=lambda pair: str(pair[0])):
            await _refund_grant_amount(
                session,
                workspace_id=hold.workspace_id,
                grant_id=grant_id,
                run_id=hold.run_id,
                amount_usd=-net_amount,
                reason=_REVERSAL_REASON_FAILED,
                idempotency_key=f"failed_reversal:{hold.run_id}:{grant_id}",
                now=now,
            )
        hold.charged_usd = ZERO

    async def _settle_succeeded_run(
        self, session: AsyncSession, hold: BalanceHold, *, now: datetime
    ) -> None:
        if hold.charged_usd > hold.price_usd:
            excess = quantize_money(hold.charged_usd - hold.price_usd)
            await _reverse_excess_into_grants(
                session,
                hold=hold,
                excess_usd=excess,
                reason=_REVERSAL_REASON_FALLBACK,
                key_prefix="fallback_refund",
                now=now,
            )
            hold.charged_usd = hold.price_usd
            return
        remainder = quantize_money(hold.price_usd - hold.charged_usd)
        if remainder <= ZERO or hold.status != DbBalanceHoldStatus.ACTIVE:
            return
        alloc_rows = (
            await session.scalars(
                select(BalanceHoldAllocation).where(BalanceHoldAllocation.run_id == hold.run_id)
            )
        ).all()
        prefer = tuple(row.grant_id for row in alloc_rows)
        grants = await _load_grant_snapshots(session, hold.workspace_id, exclude_run_id=hold.run_id)
        slices = allocate_amount(grants, remainder, hold.engine, now=now, prefer_grant_ids=prefer)
        settled = ZERO
        for grant_id, amount in slices:
            inserted = await _insert_ledger_idempotent(
                session,
                _LedgerRowSpec(
                    workspace_id=hold.workspace_id,
                    kind=LedgerKind.RUN_SETTLEMENT,
                    amount_usd=-amount,
                    run_id=hold.run_id,
                    grant_id=grant_id,
                    idempotency_key=f"run_settlement:{hold.run_id}:{grant_id}",
                    created_at=now,
                ),
            )
            if inserted is not None:
                settled = quantize_money(settled + amount)
        hold.charged_usd = quantize_money(hold.charged_usd + settled)

    async def _settle_partial_run(
        self, session: AsyncSession, hold: BalanceHold, *, now: datetime
    ) -> None:
        if hold.charged_usd > hold.price_usd:
            excess = quantize_money(hold.charged_usd - hold.price_usd)
            await _reverse_excess_into_grants(
                session,
                hold=hold,
                excess_usd=excess,
                reason=_REVERSAL_REASON_FALLBACK,
                key_prefix="fallback_refund",
                now=now,
            )
            hold.charged_usd = hold.price_usd

    async def record_refund(
        self,
        session: AsyncSession,
        *,
        grant_id: UUID,
        amount_usd: Decimal,
        idempotency_key: str,
        now: datetime | None = None,
    ) -> Decimal:
        """Record a refund against ``grant_id`` (flushes; caller commits)."""
        ts = now or datetime.now(UTC)
        applied = await _apply_grant_event_with_offset(
            session,
            grant_id=grant_id,
            kind=LedgerKind.REFUND,
            amount_usd=amount_usd,
            idempotency_key=idempotency_key,
            reason=None,
            now=ts,
        )
        await session.flush()
        return applied

    async def record_dispute(
        self,
        session: AsyncSession,
        *,
        grant_id: UUID,
        amount_usd: Decimal,
        idempotency_key: str,
        now: datetime | None = None,
    ) -> Decimal:
        """Record a chargeback dispute against ``grant_id`` (flushes; caller commits)."""
        ts = now or datetime.now(UTC)
        applied = await _apply_grant_event_with_offset(
            session,
            grant_id=grant_id,
            kind=LedgerKind.ADJUSTMENT,
            amount_usd=amount_usd,
            idempotency_key=idempotency_key,
            reason=_REASON_DISPUTE,
            now=ts,
        )
        await session.flush()
        return applied

    async def resolve_dispute_won(
        self,
        session: AsyncSession,
        *,
        grant_id: UUID,
        dispute_idempotency_key: str,
        now: datetime | None = None,
    ) -> Decimal:
        """Reverse dispute row and paired expired offset row (flushes; caller commits)."""
        ts = now or datetime.now(UTC)
        grant = await session.get(CreditLedger, grant_id)
        if grant is None:
            raise ValueError(f"Unknown grant: {grant_id}")
        await _lock_workspace(session, grant.workspace_id)
        rows = (
            await session.scalars(
                select(CreditLedger).where(
                    CreditLedger.grant_id == grant_id,
                    CreditLedger.idempotency_key.in_(
                        (dispute_idempotency_key, f"expired_offset:{dispute_idempotency_key}")
                    ),
                )
            )
        ).all()
        by_key = {row.idempotency_key: row for row in rows}
        dispute_row = by_key.get(dispute_idempotency_key)
        if dispute_row is None:
            return ZERO
        offset_row = by_key.get(f"expired_offset:{dispute_idempotency_key}")
        await _insert_dispute_won_rows(
            session,
            workspace_id=grant.workspace_id,
            grant_id=grant_id,
            dispute_key=dispute_idempotency_key,
            dispute_amount=dispute_row.amount_usd,
            offset_amount=None if offset_row is None else offset_row.amount_usd,
            now=ts,
        )
        await session.flush()
        return quantize_money(-dispute_row.amount_usd)

    async def create_withdrawal_attempt(
        self,
        session: AsyncSession,
        *,
        grant_id: UUID,
        retained_used_usd: Decimal,
        refund_amount_usd: Decimal,
        payment_id: UUID | None = None,
        status: WithdrawalAttemptStatus = WithdrawalAttemptStatus.PENDING,
        now: datetime | None = None,
    ) -> WithdrawalAttemptView:
        """Persist a withdrawal attempt freezing ``grant_id`` (flushes; caller commits)."""
        ts = now or datetime.now(UTC)
        grant = await session.get(CreditLedger, grant_id)
        if grant is None:
            raise ValueError(f"Unknown grant: {grant_id}")
        await _lock_workspace(session, grant.workspace_id)
        existing = await session.scalar(
            select(WithdrawalAttempt).where(WithdrawalAttempt.grant_id == grant_id)
        )
        if existing is not None:
            return _withdrawal_view(existing)
        attempt = WithdrawalAttempt(
            workspace_id=grant.workspace_id,
            grant_id=grant_id,
            payment_id=payment_id,
            retained_used_usd=quantize_money(retained_used_usd),
            refund_amount_usd=quantize_money(refund_amount_usd),
            released_hold_refund_usd=ZERO,
            status=DbWithdrawalAttemptStatus(status.value),
            created_at=ts,
            updated_at=ts,
        )
        session.add(attempt)
        await session.flush()
        return _withdrawal_view(attempt)

    async def record_withdrawal_refund_failed(
        self,
        session: AsyncSession,
        *,
        attempt_id: UUID,
        refund_id: str,
        failed_amount_usd: Decimal,
        failure_reason: str,
        next_retry_at: datetime | None = None,
        now: datetime | None = None,
    ) -> WithdrawalAttemptView:
        """Reverse failed withdrawal refund back into the grant while keeping it frozen (§9)."""
        ts = now or datetime.now(UTC)
        attempt = await session.get(WithdrawalAttempt, attempt_id)
        if attempt is None:
            raise ValueError(f"Unknown withdrawal attempt: {attempt_id}")
        await _lock_workspace(session, attempt.workspace_id)
        await session.refresh(attempt)
        inserted = await _insert_ledger_idempotent(
            session,
            _LedgerRowSpec(
                workspace_id=attempt.workspace_id,
                kind=LedgerKind.ADJUSTMENT,
                amount_usd=failed_amount_usd,
                grant_id=attempt.grant_id,
                reason=_REASON_REFUND_FAILED,
                idempotency_key=f"withdrawal_refund_failed:{refund_id}",
                created_at=ts,
            ),
        )
        if inserted is None:
            return _withdrawal_view(attempt)
        attempt.status = DbWithdrawalAttemptStatus.REFUND_FAILED
        attempt.failure_reason = failure_reason[:128]
        attempt.retry_count += 1
        attempt.next_retry_at = next_retry_at
        await session.flush()
        return _withdrawal_view(attempt)

    async def list_workspaces_with_active_holds(self) -> tuple[UUID, ...]:
        async with self._session_factory() as session:
            ids = (
                await session.scalars(
                    select(BalanceHold.workspace_id)
                    .where(BalanceHold.status == DbBalanceHoldStatus.ACTIVE)
                    .distinct()
                )
            ).all()
        return tuple(sorted(ids, key=str))

    async def release_workspace_active_holds(
        self, session: AsyncSession, workspace_id: UUID, *, now: datetime
    ) -> int:
        """Release active holds for one workspace without extra settlement (caller commits)."""
        await _lock_workspace(session, workspace_id)
        holds = (
            await session.scalars(
                select(BalanceHold).where(
                    BalanceHold.workspace_id == workspace_id,
                    BalanceHold.status == DbBalanceHoldStatus.ACTIVE,
                )
            )
        ).all()
        for hold in holds:
            await _release_hold(session, hold, now=now)
        await session.flush()
        return len(holds)

    async def catch_up_unsettled_runs(
        self,
        *,
        now: datetime | None = None,
        min_age: timedelta = timedelta(minutes=2),
    ) -> CatchUpResult:
        """Catch up terminal runs with active holds, failed charges, or fallback excess (§10.6)."""
        ts = now or datetime.now(UTC)
        cutoff = ts - min_age
        async with self._session_factory() as session:
            candidates = (
                await session.execute(
                    select(BalanceHold.run_id, Run.state)
                    .join(Run, Run.id == BalanceHold.run_id)
                    .where(
                        (BalanceHold.status == DbBalanceHoldStatus.ACTIVE)
                        | ((Run.state == "failed") & (BalanceHold.charged_usd > 0))
                        | (BalanceHold.charged_usd > BalanceHold.price_usd),
                        BalanceHold.updated_at <= cutoff,
                        Run.state.in_(("succeeded", "failed", "cancelled", "skipped")),
                    )
                )
            ).all()
        settled = 0
        for run_id, state in candidates:
            async with self._session_factory() as session:
                usage_ids = (
                    await session.scalars(
                        select(UsageEvent.id)
                        .where(UsageEvent.run_id == run_id)
                        .order_by(UsageEvent.created_at, UsageEvent.id)
                    )
                ).all()
            for usage_id in usage_ids:
                await self.record_call_debit(run_id=run_id, usage_event_id=usage_id, now=ts)
            await self.settle_run(run_id=run_id, outcome=state, now=ts)
            settled += 1
        return CatchUpResult(inspected_runs=len(candidates), settled_runs=settled)

    async def list_workspaces_with_expired_grants(self, *, now: datetime) -> tuple[UUID, ...]:
        async with self._session_factory() as session:
            ids = (
                await session.scalars(
                    select(CreditLedger.workspace_id)
                    .where(
                        CreditLedger.kind.in_(_GRANT_DB_KINDS),
                        CreditLedger.expires_at.is_not(None),
                        CreditLedger.expires_at <= now,
                    )
                    .distinct()
                )
            ).all()
        return tuple(sorted(ids, key=str))

    async def expire_workspace_grants(
        self, session: AsyncSession, workspace_id: UUID, *, now: datetime
    ) -> ExpiryResult:
        """Expire free grant remainders for one workspace (flushes; caller commits)."""
        await _lock_workspace(session, workspace_id)
        grants = await _load_grant_snapshots(session, workspace_id)
        expired_count = 0
        expired_total = ZERO
        for grant in grants:
            if not grant.is_expired(now):
                continue
            free = grant.free_for_expiry()
            if free <= ZERO:
                continue
            inserted = await _insert_ledger_idempotent(
                session,
                _LedgerRowSpec(
                    workspace_id=workspace_id,
                    kind=LedgerKind.EXPIRY,
                    amount_usd=-free,
                    grant_id=grant.grant_id,
                    reason=_REASON_EXPIRY,
                    idempotency_key=f"grant_expiry:{grant.grant_id}:{now.isoformat()}",
                    created_at=now,
                ),
            )
            if inserted is not None:
                expired_count += 1
                expired_total = quantize_money(expired_total + free)
        await session.flush()
        return ExpiryResult(expired_grants=expired_count, expired_usd=expired_total)

    async def get_balance(self, workspace_id: UUID, *, now: datetime | None = None) -> BalanceView:
        ts = now or datetime.now(UTC)
        async with self._session_factory() as session:
            raw_sum = await session.scalar(
                select(func.coalesce(func.sum(CreditLedger.amount_usd), 0)).where(
                    CreditLedger.workspace_id == workspace_id
                )
            )
            held_sum = await session.scalar(
                select(func.coalesce(func.sum(BalanceHold.held_usd), 0)).where(
                    BalanceHold.workspace_id == workspace_id,
                    BalanceHold.status == DbBalanceHoldStatus.ACTIVE,
                )
            )
            grants = await _load_grant_snapshots(session, workspace_id)
        return BalanceView(
            workspace_id=workspace_id,
            balance_usd=quantize_money(Decimal(str(raw_sum or 0))),
            debt_usd=workspace_debt(grants),
            held_usd=quantize_money(Decimal(str(held_sum or 0))),
            available_fast_usd=available_balance_for_engine(grants, "fast", now=ts),
            available_deep_usd=available_balance_for_engine(grants, "deep", now=ts),
        )

    async def list_ledger_entries(
        self, workspace_id: UUID, *, limit: int = 50, offset: int = 0
    ) -> tuple[LedgerEntryView, ...]:
        bounded = max(1, min(limit, 200))
        async with self._session_factory() as session:
            rows = (
                await session.scalars(
                    select(CreditLedger)
                    .where(CreditLedger.workspace_id == workspace_id)
                    .order_by(CreditLedger.created_at.desc(), CreditLedger.id.desc())
                    .limit(bounded)
                    .offset(max(0, offset))
                )
            ).all()
        return tuple(_entry_view(row) for row in rows)

    async def get_workspace_charge_summary(
        self, workspace_id: UUID, *, since: datetime, until: datetime
    ) -> WorkspaceChargeSummary:
        """Workspace charge summary from ``credit_ledger`` without repository joins (§11.3)."""
        day_expr = func.date_trunc("day", func.timezone("UTC", CreditLedger.created_at))
        async with self._session_factory() as session:
            rows = (
                await session.execute(
                    select(
                        day_expr.label("day"),
                        func.coalesce(func.sum(-CreditLedger.amount_usd), 0).label("charged"),
                    )
                    .where(
                        CreditLedger.workspace_id == workspace_id,
                        CreditLedger.created_at >= since,
                        CreditLedger.created_at < until,
                        (
                            CreditLedger.kind.in_(_CHARGE_DB_KINDS)
                            | (
                                (CreditLedger.kind == DbLedgerKind.ADJUSTMENT)
                                & CreditLedger.reason.in_(
                                    (_REVERSAL_REASON_FAILED, _REVERSAL_REASON_FALLBACK)
                                )
                            )
                        ),
                    )
                    .group_by(day_expr)
                    .order_by(day_expr)
                )
            ).all()
        days = tuple(
            WorkspaceChargeDay(
                day=row.day.date(),
                charged_usd=quantize_money(Decimal(str(row.charged or 0))),
            )
            for row in rows
        )
        total = quantize_money(sum((item.charged_usd for item in days), ZERO))
        return WorkspaceChargeSummary(
            workspace_id=workspace_id,
            since=since,
            until=until,
            total_charged_usd=total,
            days=days,
        )


class SqlAlchemyBillingMaintenanceUnitOfWork:
    """Per-workspace transaction wrapper for billing grant expiry and hold release."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        store: SqlAlchemyBillingLedgerStore,
    ) -> None:
        self._session_factory = session_factory
        self._store = store
        self._session: AsyncSession | None = None

    async def __aenter__(self) -> Self:
        self._session = self._session_factory()
        await self._session.__aenter__()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        if self._session is None:
            return
        try:
            if exc_type is not None:
                await self._session.rollback()
        finally:
            await self._session.__aexit__(exc_type, exc, traceback)
            self._session = None

    async def expire_workspace_grants(self, workspace_id: UUID, *, now: datetime) -> ExpiryResult:
        assert self._session is not None
        return await self._store.expire_workspace_grants(self._session, workspace_id, now=now)

    async def release_workspace_active_holds(self, workspace_id: UUID, *, now: datetime) -> int:
        assert self._session is not None
        return await self._store.release_workspace_active_holds(
            self._session, workspace_id, now=now
        )

    async def commit(self) -> None:
        assert self._session is not None
        await self._session.commit()

    async def rollback(self) -> None:
        assert self._session is not None
        await self._session.rollback()
