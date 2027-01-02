"""Grant ordering, hold availability, allocation, and debt rules (ADR 0002 §5, §5.1–§5.2)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum
from uuid import UUID

from app.modules.billing.domain.pricing import ZERO, quantize_money


class LedgerKind(StrEnum):
    TOP_UP = "top_up"
    USAGE_DEBIT = "usage_debit"
    ADJUSTMENT = "adjustment"
    SUBSCRIPTION_GRANT = "subscription_grant"
    PROMO = "promo"
    RUN_SETTLEMENT = "run_settlement"
    EXPIRY = "expiry"
    REFUND = "refund"


class BalanceHoldStatus(StrEnum):
    ACTIVE = "active"
    RELEASED = "released"


class WithdrawalAttemptStatus(StrEnum):
    PENDING = "pending"
    REFUND_FAILED = "refund_failed"
    SUCCEEDED = "succeeded"
    CLOSED_NO_REFUND = "closed_no_refund"
    MANUAL_PAYOUT_REQUIRED = "manual_payout_required"
    DISPUTED = "disputed"


GRANT_KINDS: frozenset[LedgerKind] = frozenset(
    {LedgerKind.SUBSCRIPTION_GRANT, LedgerKind.PROMO, LedgerKind.TOP_UP}
)
DEBT_PAYOFF_ELIGIBLE_KINDS: frozenset[LedgerKind] = frozenset(
    {LedgerKind.SUBSCRIPTION_GRANT, LedgerKind.TOP_UP}
)
SOURCE_PRIORITY: dict[LedgerKind, int] = {
    LedgerKind.SUBSCRIPTION_GRANT: 0,
    LedgerKind.PROMO: 1,
    LedgerKind.TOP_UP: 2,
}
_FAR_FUTURE = datetime.max.replace(tzinfo=UTC)
_DEEP_EXCLUDED_KINDS: frozenset[LedgerKind] = frozenset({LedgerKind.PROMO})


@dataclass(frozen=True)
class GrantSnapshot:
    """Computed live state of one grant row inside a locked workspace snapshot."""

    grant_id: UUID
    kind: LedgerKind
    amount_usd: Decimal
    balance_usd: Decimal
    expires_at: datetime | None
    created_at: datetime
    held_by_others_usd: Decimal = ZERO
    held_by_self_usd: Decimal = ZERO
    withdrawal_frozen: bool = False

    def is_expired(self, now: datetime) -> bool:
        return self.expires_at is not None and self.expires_at <= now

    def eligible_for(self, engine: str, *, now: datetime) -> bool:
        if self.withdrawal_frozen or self.is_expired(now):
            return False
        return not (engine == "deep" and self.kind in _DEEP_EXCLUDED_KINDS)

    def spendable_by_run(self, engine: str, *, now: datetime) -> Decimal:
        """Free balance; of an expired or frozen grant only the run's own hold (ADR §5, §9)."""
        if engine == "deep" and self.kind in _DEEP_EXCLUDED_KINDS:
            return ZERO
        free = self.free_for_others()
        if self.withdrawal_frozen or self.is_expired(now):
            return min(free, self.held_by_self_usd)
        return free

    def free_for_others(self) -> Decimal:
        """Balance available for a new hold/debit without touching other runs' holds."""
        free = quantize_money(self.balance_usd - self.held_by_others_usd)
        return free if free > ZERO else ZERO

    def free_for_expiry(self) -> Decimal:
        """Balance that hourly expiry may burn without touching any active hold (ADR §5.2)."""
        held = quantize_money(self.held_by_others_usd + self.held_by_self_usd)
        free = quantize_money(self.balance_usd - held)
        return free if free > ZERO else ZERO


def grant_sort_key(grant: GrantSnapshot) -> tuple[int, datetime, datetime, UUID]:
    """Deterministic consumption order (ADR 0002 §5).

    subscription_grant -> promo -> top_up; earliest expires_at; earliest created_at; id.
    """
    return (
        SOURCE_PRIORITY.get(grant.kind, 99),
        grant.expires_at or _FAR_FUTURE,
        grant.created_at,
        grant.grant_id,
    )


def debt_sort_key(grant: GrantSnapshot) -> tuple[datetime, datetime, UUID]:
    """Deterministic debt payoff order across multiple negative grants (ADR 0002 §5)."""
    return (grant.expires_at or _FAR_FUTURE, grant.created_at, grant.grant_id)


def workspace_debt(grants: list[GrantSnapshot]) -> Decimal:
    """Negative sum of all grants whose balance fell below zero (refund/dispute debt)."""
    return quantize_money(sum((g.balance_usd for g in grants if g.balance_usd < ZERO), ZERO))


def available_balance_for_engine(
    grants: list[GrantSnapshot],
    engine: str,
    *,
    now: datetime,
) -> Decimal:
    """Available balance for ``engine`` per ADR 0002 §5 and §5.2.

    Includes workspace debt (even on expired grants), excludes withdrawal-frozen and
    expired grants from positive balance (except the run's own hold), and subtracts
    only other runs' holds on grants eligible for ``engine``.
    """
    debt = workspace_debt(grants)
    positive = sum(
        (g.spendable_by_run(engine, now=now) for g in grants),
        ZERO,
    )
    return quantize_money(debt + positive)


def allocate_amount(
    grants: list[GrantSnapshot],
    amount: Decimal,
    engine: str,
    *,
    now: datetime,
    prefer_grant_ids: tuple[UUID, ...] = (),
) -> tuple[tuple[UUID, Decimal], ...]:
    """Allocate ``amount`` across eligible grants in ADR §5 order.

    When ``prefer_grant_ids`` is given (e.g. debiting a run's own held grants first),
    those grants are consumed before other eligible grants; zero slices are omitted.
    """
    remaining = quantize_money(amount)
    if remaining <= ZERO:
        return ()
    preferred = set(prefer_grant_ids)
    eligible = [g for g in grants if g.spendable_by_run(engine, now=now) > ZERO]
    eligible.sort(key=lambda g: (0 if g.grant_id in preferred else 1, *grant_sort_key(g)))

    slices: list[tuple[UUID, Decimal]] = []
    for grant in eligible:
        if remaining <= ZERO:
            break
        take = min(grant.spendable_by_run(engine, now=now), remaining)
        if take > ZERO:
            slices.append((grant.grant_id, quantize_money(take)))
            remaining = quantize_money(remaining - take)
    return tuple(slices)


def allocate_debt_payoff(
    grants: list[GrantSnapshot],
    incoming_amount: Decimal,
    *,
    incoming_kind: LedgerKind,
) -> tuple[tuple[UUID, Decimal], ...]:
    """Allocate debt payoff slices for a new ``top_up`` or ``subscription_grant``.

    ``promo`` grants never pay off debt (ADR 0002 §5).
    """
    if incoming_kind not in DEBT_PAYOFF_ELIGIBLE_KINDS:
        return ()
    available = quantize_money(incoming_amount)
    if available <= ZERO:
        return ()
    debts = sorted((g for g in grants if g.balance_usd < ZERO), key=debt_sort_key)
    slices: list[tuple[UUID, Decimal]] = []
    for grant in debts:
        if available <= ZERO:
            break
        owed = quantize_money(-grant.balance_usd)
        payoff = min(owed, available)
        if payoff > ZERO:
            slices.append((grant.grant_id, payoff))
            available = quantize_money(available - payoff)
    return tuple(slices)


def expired_grant_debt_adjustment(
    *,
    grant_amount: Decimal,
    already_refunded_or_disputed: Decimal,
    expired_amount: Decimal,
    already_offset: Decimal,
    event_amount: Decimal,
) -> tuple[Decimal, Decimal]:
    """Split a refund/dispute on an expired grant into ``(applied_event, expiry_offset)``.

    The full event row (negative) matches Stripe, capped so total refunds + disputes
    never exceed ``grant_amount``. For the portion that had already expired unused,
    a positive ``expiry_offset`` prevents burning money that was never spent — leaving
    negative balance only on the spent portion (ADR 0002 §5).
    """
    cap = quantize_money(max(ZERO, grant_amount - already_refunded_or_disputed))
    applied = quantize_money(min(max(ZERO, event_amount), cap))
    if applied <= ZERO:
        return ZERO, ZERO
    remaining_expired = quantize_money(max(ZERO, expired_amount - already_offset))
    offset = quantize_money(min(applied, remaining_expired))
    return applied, offset
