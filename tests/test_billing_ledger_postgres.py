"""PostgreSQL integration tests for billing ledger, holds, expiry, and catch-up (#371 Part 1)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.infrastructure.db.enums import (
    BalanceHoldStatus as DbBalanceHoldStatus,
)
from app.common.infrastructure.db.enums import (
    LedgerKind as DbLedgerKind,
)
from app.common.infrastructure.db.enums import (
    PaymentStatus,
)
from app.modules.analytics.infrastructure.usage_ledger import SqlAlchemyUsageLedger
from app.modules.billing.application.service import (
    expire_grants,
    release_active_holds_for_disabled_flag,
)
from app.modules.billing.domain.ledger import LedgerKind, WithdrawalAttemptStatus
from app.modules.billing.domain.pricing import PlanTier
from app.modules.billing.infrastructure.ledger_store import (
    SqlAlchemyBillingLedgerStore,
    SqlAlchemyBillingMaintenanceUnitOfWork,
)
from app.modules.billing.infrastructure.models import BalanceHold, CreditLedger, Payment
from app.modules.reviews.application.llm import LlmUsage, RunCallContext
from tests.portal_postgres import PR_CLOSED, PR_OPEN, RUN_ATTEMPTED, RUN_DONE, WS_A, WS_B, Env

pytest_plugins = ("tests.portal_postgres",)
pytestmark = pytest.mark.integration

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)


async def _seed_payment(
    sessions: async_sessionmaker[AsyncSession],
    amount: Decimal,
    *,
    workspace_id: UUID = WS_A,
) -> UUID:
    payment_id = uuid4()
    async with sessions.begin() as session:
        session.add(
            Payment(
                id=payment_id,
                workspace_id=workspace_id,
                provider="stripe",
                provider_payment_id=f"pi_{payment_id.hex}",
                amount_usd=amount,
                status=PaymentStatus.PAID,
                paid_at=NOW,
            )
        )
    return payment_id


async def _ledger_sum(
    sessions: async_sessionmaker[AsyncSession],
    *,
    workspace_id: UUID = WS_A,
) -> Decimal:
    async with sessions() as session:
        total = await session.scalar(
            select(func.coalesce(func.sum(CreditLedger.amount_usd), 0)).where(
                CreditLedger.workspace_id == workspace_id
            )
        )
    return Decimal(str(total or 0)).quantize(Decimal("0.000001"))


async def _grant_balance(sessions: async_sessionmaker[AsyncSession], grant_id: UUID) -> Decimal:
    async with sessions() as session:
        total = await session.scalar(
            select(func.coalesce(func.sum(CreditLedger.amount_usd), 0)).where(
                (CreditLedger.id == grant_id) | (CreditLedger.grant_id == grant_id)
            )
        )
    return Decimal(str(total or 0)).quantize(Decimal("0.000001"))


async def _usage_event(sessions: async_sessionmaker[AsyncSession], run_id: UUID) -> UUID:
    ledger = SqlAlchemyUsageLedger(sessions)
    return await ledger.record(
        RunCallContext(
            run_id=run_id,
            workspace_id=WS_A,
            attempt=1,
            engine="fast",
            deadline=NOW + timedelta(minutes=5),
        ),
        LlmUsage(
            provider="test",
            model="test-model",
            operation="review",
            tokens_in=100,
            tokens_out=50,
            cache_read_tokens=0,
            cost_usd=Decimal("0.010000"),
        ),
    )


async def _extra_run(
    sessions: async_sessionmaker[AsyncSession],
    *,
    code_change_id: UUID = PR_OPEN,
    state: str = "running",
) -> UUID:
    run_id = uuid4()
    async with sessions.begin() as session:
        await session.execute(
            text(
                "INSERT INTO runs (id, code_change_id, base_sha, head_sha, trigger, state, "
                "engine, rule_version_id, prompt_version_id, attempt, idempotency_key, "
                "available_at, created_at) "
                "SELECT :id, :pr, base_sha, :sha, 'rerun', :state, engine, rule_version_id, "
                "prompt_version_id, 1, :key, :ts, :ts "
                "FROM runs WHERE id = :src"
            ),
            {
                "id": run_id,
                "pr": code_change_id,
                "sha": run_id.hex.ljust(40, "a")[:40],
                "state": state,
                "key": f"billing-test-{run_id.hex}",
                "ts": NOW,
                "src": RUN_ATTEMPTED,
            },
        )
    return run_id


async def _tx(
    sessions: async_sessionmaker[AsyncSession],
    fn: Any,
    **kwargs: Any,
) -> Any:
    async with sessions.begin() as session:
        return await fn(session, **kwargs)


def _uow_factory(
    sessions: async_sessionmaker[AsyncSession],
    store: SqlAlchemyBillingLedgerStore,
) -> Any:
    return lambda: SqlAlchemyBillingMaintenanceUnitOfWork(sessions, store)


def test_billing_split_debit_rounding_settlement_and_idempotency(portal_env: Env) -> None:
    """Split debit across sub+top_up, 25% rounding, settlement remainder, and idempotency."""

    async def scenario() -> None:
        engine = portal_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        store = SqlAlchemyBillingLedgerStore(sessions)
        try:
            pay = await _seed_payment(sessions, Decimal("0.100000"))
            sub = await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.SUBSCRIPTION_GRANT,
                amount_usd=Decimal("0.050000"),
                expires_at=NOW + timedelta(days=30),
                idempotency_key="sub-1",
                created_at=NOW,
            )
            top = await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("0.100000"),
                payment_id=pay,
                expires_at=NOW + timedelta(days=365),
                idempotency_key="top-1",
                created_at=NOW,
            )
            assert sub is not None and top is not None

            hold = await _tx(
                sessions,
                store.acquire_hold,
                run_id=RUN_ATTEMPTED,
                workspace_id=WS_A,
                plan_tier=PlanTier.STARTER,
                engine="fast",
                now=NOW,
            )
            assert hold is not None
            repeat_hold = await _tx(
                sessions,
                store.acquire_hold,
                run_id=RUN_ATTEMPTED,
                workspace_id=WS_A,
                plan_tier=PlanTier.STARTER,
                engine="fast",
                now=NOW,
            )
            assert repeat_hold == hold

            fixed = await _tx(
                sessions,
                store.fix_run_price_and_update_hold,
                run_id=RUN_ATTEMPTED,
                allowed_changed_lines=100,
                calls_model=True,
                now=NOW,
            )
            assert fixed is not None and fixed.price_usd == Decimal("0.135714")

            u1 = await _usage_event(sessions, RUN_ATTEMPTED)
            u2 = await _usage_event(sessions, RUN_ATTEMPTED)
            d1 = await store.record_call_debit(run_id=RUN_ATTEMPTED, usage_event_id=u1, now=NOW)
            assert await store.record_call_debit(
                run_id=RUN_ATTEMPTED, usage_event_id=u1, now=NOW
            ) == Decimal("0.000000")
            d2 = await store.record_call_debit(run_id=RUN_ATTEMPTED, usage_event_id=u2, now=NOW)
            assert d1 == Decimal("0.033928")
            assert d2 == Decimal("0.033928")

            total_charged = await store.settle_run(
                run_id=RUN_ATTEMPTED, outcome="succeeded", now=NOW
            )
            assert total_charged == Decimal("0.135714")
            assert await store.settle_run(
                run_id=RUN_ATTEMPTED, outcome="succeeded", now=NOW
            ) == Decimal("0.135714")
            assert await _ledger_sum(sessions) == Decimal("0.014286")

            summary = await store.get_workspace_charge_summary(
                WS_A, since=NOW - timedelta(days=1), until=NOW + timedelta(days=1)
            )
            assert summary.total_charged_usd == Decimal("0.135714")
            assert len(summary.days) == 1
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_billing_fallback_refund_order_and_failed_reversal_on_expired_grant(
    portal_env: Env,
) -> None:
    """Deep->fast refunds in reverse §5 order; failed reverses and expires unused remainder."""

    async def scenario() -> None:
        engine = portal_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        store = SqlAlchemyBillingLedgerStore(sessions)
        try:
            pay = await _seed_payment(sessions, Decimal("5.000000"))
            older_top = await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("5.000000"),
                payment_id=pay,
                expires_at=NOW + timedelta(days=365),
                idempotency_key="older-top",
                created_at=NOW,
            )
            newer_sub = await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.SUBSCRIPTION_GRANT,
                amount_usd=Decimal("0.300000"),
                expires_at=NOW + timedelta(hours=1),
                idempotency_key="newer-sub",
                created_at=NOW + timedelta(seconds=10),
            )
            assert older_top is not None and newer_sub is not None

            await _tx(
                sessions,
                store.acquire_hold,
                run_id=RUN_ATTEMPTED,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="deep",
                now=NOW,
            )
            await _tx(
                sessions,
                store.fix_run_price_and_update_hold,
                run_id=RUN_ATTEMPTED,
                allowed_changed_lines=500,
                calls_model=True,
                now=NOW,
            )
            # Two deep calls at 25% of $1.00 = $0.50: $0.30 from newer_sub + $0.20 from older_top.
            for _ in range(2):
                ue = await _usage_event(sessions, RUN_ATTEMPTED)
                await store.record_call_debit(run_id=RUN_ATTEMPTED, usage_event_id=ue, now=NOW)
            # Fallback to fast ($0.20): refund $0.30 in reverse §5 order (top_up first).
            await _tx(sessions, store.apply_engine_fallback, run_id=RUN_ATTEMPTED, now=NOW)
            assert await store.settle_run(
                run_id=RUN_ATTEMPTED, outcome="cancelled", now=NOW
            ) == Decimal("0.200000")
            assert await _grant_balance(sessions, older_top) == Decimal("5.000000")
            assert await _grant_balance(sessions, newer_sub) == Decimal("0.100000")

            # Second run fails after newer_sub expires -> reversal burns only positive remainder.
            r2 = await _extra_run(sessions)
            await _tx(
                sessions,
                store.acquire_hold,
                run_id=r2,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="fast",
                now=NOW,
            )
            await _tx(
                sessions,
                store.fix_run_price_and_update_hold,
                run_id=r2,
                allowed_changed_lines=100,
                calls_model=True,
                now=NOW,
            )
            ue2 = await _usage_event(sessions, r2)
            await store.record_call_debit(run_id=r2, usage_event_id=ue2, now=NOW)
            after_expiry = NOW + timedelta(hours=2)
            assert await store.settle_run(run_id=r2, outcome="failed", now=after_expiry) == Decimal(
                "0.000000"
            )
            await expire_grants(store, _uow_factory(sessions, store), now=after_expiry)
            assert await _grant_balance(sessions, newer_sub) == Decimal("0.000000")
            assert await _grant_balance(sessions, older_top) == Decimal("5.000000")
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_billing_run_spends_own_hold_on_expired_or_frozen_grant(portal_env: Env) -> None:
    """Run consumes its own hold even after grant expiry or withdrawal freeze; AC10 rejects new."""

    async def scenario() -> None:
        engine = portal_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        store = SqlAlchemyBillingLedgerStore(sessions)
        try:
            # Case 1: grant expires during run, no other grant -> charges $0.20 from its hold.
            p1 = await _seed_payment(sessions, Decimal("0.200000"))
            g1 = await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("0.200000"),
                payment_id=p1,
                expires_at=NOW + timedelta(minutes=30),
                idempotency_key="exp-solo",
                created_at=NOW,
            )
            await _tx(
                sessions,
                store.acquire_hold,
                run_id=RUN_ATTEMPTED,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="fast",
                now=NOW,
            )
            await _tx(
                sessions,
                store.fix_run_price_and_update_hold,
                run_id=RUN_ATTEMPTED,
                allowed_changed_lines=100,
                calls_model=True,
                now=NOW,
            )
            await _usage_event(sessions, RUN_ATTEMPTED)
            later = NOW + timedelta(hours=1)
            assert await store.settle_run(
                run_id=RUN_ATTEMPTED, outcome="succeeded", now=later
            ) == Decimal("0.200000")
            assert await _grant_balance(sessions, g1) == Decimal("0.000000")

            # Case 2: grant expires during run, second grant exists -> charges first, keeps second.
            p2 = await _seed_payment(sessions, Decimal("0.200000"))
            g2 = await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("0.200000"),
                payment_id=p2,
                expires_at=later + timedelta(minutes=30),
                idempotency_key="exp-first",
                created_at=later,
            )
            p3 = await _seed_payment(sessions, Decimal("1.000000"))
            g3 = await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("1.000000"),
                payment_id=p3,
                expires_at=later + timedelta(days=30),
                idempotency_key="exp-second",
                created_at=later + timedelta(seconds=5),
            )
            r2 = await _extra_run(sessions)
            await _tx(
                sessions,
                store.acquire_hold,
                run_id=r2,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="fast",
                now=later,
            )
            await _tx(
                sessions,
                store.fix_run_price_and_update_hold,
                run_id=r2,
                allowed_changed_lines=100,
                calls_model=True,
                now=later,
            )
            await _usage_event(sessions, r2)
            much_later = later + timedelta(hours=1)
            assert await store.settle_run(
                run_id=r2, outcome="succeeded", now=much_later
            ) == Decimal("0.200000")
            assert await _grant_balance(sessions, g2) == Decimal("0.000000")
            assert await _grant_balance(sessions, g3) == Decimal("1.000000")
            async with sessions.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state='succeeded' WHERE id=:id"), {"id": r2}
                )

            # Case 3: withdrawal freeze during run -> run still spends its hold; new hold gets None.
            r3 = await _extra_run(sessions, code_change_id=PR_CLOSED)
            await _tx(
                sessions,
                store.acquire_hold,
                run_id=r3,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="fast",
                now=much_later,
            )
            await _tx(
                sessions,
                store.fix_run_price_and_update_hold,
                run_id=r3,
                allowed_changed_lines=100,
                calls_model=True,
                now=much_later,
            )
            await _tx(
                sessions,
                store.create_withdrawal_attempt,
                grant_id=g3,
                retained_used_usd=Decimal("0"),
                refund_amount_usd=Decimal("0.800000"),
                payment_id=p3,
                status=WithdrawalAttemptStatus.PENDING,
                now=much_later,
            )
            r4 = await _extra_run(sessions, code_change_id=PR_OPEN)
            assert (
                await _tx(
                    sessions,
                    store.acquire_hold,
                    run_id=r4,
                    workspace_id=WS_A,
                    plan_tier=PlanTier.PAYG,
                    engine="fast",
                    now=much_later,
                )
                is None
            )
            await _usage_event(sessions, r3)
            assert await store.settle_run(
                run_id=r3, outcome="succeeded", now=much_later
            ) == Decimal("0.200000")
            assert await _grant_balance(sessions, g3) == Decimal("0.800000")
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_billing_dispute_refund_failed_retry_and_expired_reversal(portal_env: Env) -> None:
    """Expired refund/dispute offset uses already_offset; refund_failed idempotent and retryable."""

    async def scenario() -> None:
        engine = portal_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        store = SqlAlchemyBillingLedgerStore(sessions)
        try:
            # 1) Grant $10: spend $1, refund $5 before expiry, expire $4, dispute $5 -> debt -$1.
            p1 = await _seed_payment(sessions, Decimal("10.000000"))
            g1 = await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("10.000000"),
                payment_id=p1,
                expires_at=NOW + timedelta(hours=1),
                idempotency_key="g1",
                created_at=NOW,
            )
            await _tx(
                sessions,
                store.acquire_hold,
                run_id=RUN_ATTEMPTED,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="deep",
                now=NOW,
            )
            await _tx(
                sessions,
                store.fix_run_price_and_update_hold,
                run_id=RUN_ATTEMPTED,
                allowed_changed_lines=100,
                calls_model=True,
                now=NOW,
            )
            await _usage_event(sessions, RUN_ATTEMPTED)
            await store.settle_run(run_id=RUN_ATTEMPTED, outcome="succeeded", now=NOW)
            await _tx(
                sessions,
                store.record_refund,
                grant_id=g1,
                amount_usd=Decimal("5.000000"),
                idempotency_key="rf-pre",
                now=NOW,
            )
            later = NOW + timedelta(hours=2)
            exp = await expire_grants(store, _uow_factory(sessions, store), now=later)
            assert exp.expired_usd == Decimal("4.000000")
            await _tx(
                sessions,
                store.record_dispute,
                grant_id=g1,
                amount_usd=Decimal("5.000000"),
                idempotency_key="dp-post",
                now=later,
            )
            assert await _grant_balance(sessions, g1) == Decimal("-1.000000")
            await _tx(
                sessions,
                store.resolve_dispute_won,
                grant_id=g1,
                dispute_idempotency_key="dp-post",
                now=later,
            )
            assert await _grant_balance(sessions, g1) == Decimal("0.000000")

            # 2) Run fails after full refund of expired grant -> no phantom debt left.
            p_full = await _seed_payment(sessions, Decimal("1.000000"))
            g_full = await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("1.000000"),
                payment_id=p_full,
                expires_at=later + timedelta(hours=1),
                idempotency_key="g-full",
                created_at=later,
            )
            r_fail = await _extra_run(sessions)
            await _tx(
                sessions,
                store.acquire_hold,
                run_id=r_fail,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="deep",
                now=later,
            )
            await _tx(
                sessions,
                store.fix_run_price_and_update_hold,
                run_id=r_fail,
                allowed_changed_lines=100,
                calls_model=True,
                now=later,
            )
            ue = await _usage_event(sessions, r_fail)
            await store.record_call_debit(run_id=r_fail, usage_event_id=ue, now=later)
            after_full = later + timedelta(hours=2)
            await expire_grants(store, _uow_factory(sessions, store), now=after_full)
            await _tx(
                sessions,
                store.record_refund,
                grant_id=g_full,
                amount_usd=Decimal("1.000000"),
                idempotency_key="rf-full",
                now=after_full,
            )
            assert await store.settle_run(
                run_id=r_fail, outcome="failed", now=after_full
            ) == Decimal("0.000000")
            assert await _grant_balance(sessions, g_full) == Decimal("0.000000")

            # 3) Failed withdrawal refund: duplicate event doesn't double-credit; retry works.
            p_w = await _seed_payment(sessions, Decimal("4.000000"))
            g_w = await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("4.000000"),
                payment_id=p_w,
                expires_at=after_full + timedelta(days=365),
                idempotency_key="g-w",
                created_at=after_full,
            )
            attempt = await _tx(
                sessions,
                store.create_withdrawal_attempt,
                grant_id=g_w,
                retained_used_usd=Decimal("0"),
                refund_amount_usd=Decimal("4.000000"),
                payment_id=p_w,
                status=WithdrawalAttemptStatus.PENDING,
                now=after_full,
            )
            await _tx(
                sessions,
                store.record_refund,
                grant_id=g_w,
                amount_usd=Decimal("4.000000"),
                idempotency_key="w-rf-1",
                now=after_full,
            )
            assert await _grant_balance(sessions, g_w) == Decimal("0.000000")
            first_fail = await _tx(
                sessions,
                store.record_withdrawal_refund_failed,
                attempt_id=attempt.id,
                refund_id="re_1",
                failed_amount_usd=Decimal("4.000000"),
                failure_reason="expired_or_canceled_card",
                now=after_full,
            )
            dup_fail = await _tx(
                sessions,
                store.record_withdrawal_refund_failed,
                attempt_id=attempt.id,
                refund_id="re_1",
                failed_amount_usd=Decimal("4.000000"),
                failure_reason="expired_or_canceled_card",
                now=after_full,
            )
            assert first_fail.retry_count == 1 and dup_fail.retry_count == 1
            assert await _grant_balance(sessions, g_w) == Decimal("4.000000")
            # Retry refund succeeds because refund_failed_reversal cleared the refund ceiling.
            retry_applied = await _tx(
                sessions,
                store.record_refund,
                grant_id=g_w,
                amount_usd=Decimal("4.000000"),
                idempotency_key="w-rf-2",
                now=after_full,
            )
            assert retry_applied == Decimal("4.000000")
            assert await _grant_balance(sessions, g_w) == Decimal("0.000000")
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_billing_gate2_repeat_refusal_and_flag_off_catch_up(portal_env: Env) -> None:
    """Gate 2 stays None on retry after refusal; catch-up reverses failed flag-off charges."""

    async def scenario() -> None:
        engine = portal_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        store = SqlAlchemyBillingLedgerStore(sessions)
        try:
            pay = await _seed_payment(sessions, Decimal("0.300000"))
            await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("0.300000"),
                payment_id=pay,
                expires_at=NOW + timedelta(days=365),
                idempotency_key="g2-top",
                created_at=NOW,
            )
            await _tx(
                sessions,
                store.acquire_hold,
                run_id=RUN_ATTEMPTED,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="fast",
                now=NOW,
            )
            # 2500 lines => multiplier 3 => $0.60 > $0.30 balance => Gate 2 refuses twice.
            first = await _tx(
                sessions,
                store.fix_run_price_and_update_hold,
                run_id=RUN_ATTEMPTED,
                allowed_changed_lines=2500,
                calls_model=True,
                now=NOW,
            )
            second = await _tx(
                sessions,
                store.fix_run_price_and_update_hold,
                run_id=RUN_ATTEMPTED,
                allowed_changed_lines=2500,
                calls_model=True,
                now=NOW,
            )
            assert first is None and second is None

            # Failed run whose hold was released by flag-off still gets reversed by catch-up.
            r_flag = await _extra_run(sessions)
            await _tx(
                sessions,
                store.acquire_hold,
                run_id=r_flag,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="fast",
                now=NOW,
            )
            await _tx(
                sessions,
                store.fix_run_price_and_update_hold,
                run_id=r_flag,
                allowed_changed_lines=100,
                calls_model=True,
                now=NOW,
            )
            ue = await _usage_event(sessions, r_flag)
            debited = await store.record_call_debit(run_id=r_flag, usage_event_id=ue, now=NOW)
            assert debited == Decimal("0.050000")
            released = await release_active_holds_for_disabled_flag(
                store, _uow_factory(sessions, store), now=NOW
            )
            assert released == 1
            async with sessions.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state='failed' WHERE id=:id"), {"id": r_flag}
                )
                await session.execute(
                    text("UPDATE balance_holds SET updated_at=:ts WHERE run_id=:id"),
                    {"id": r_flag, "ts": NOW},
                )
            res = await store.catch_up_unsettled_runs(now=NOW + timedelta(minutes=5))
            assert res.inspected_runs == 1 and res.settled_runs == 1
            assert await _ledger_sum(sessions) == Decimal("0.300000")
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_billing_parallel_debits_and_per_workspace_expiry_tx(portal_env: Env) -> None:
    """Concurrent claims serialize; zero check rejects 0; expiry commits per workspace."""

    async def scenario() -> None:
        engine = portal_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        store = SqlAlchemyBillingLedgerStore(sessions)
        try:
            pay = await _seed_payment(sessions, Decimal("0.400000"))
            await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("0.400000"),
                payment_id=pay,
                expires_at=NOW + timedelta(days=365),
                idempotency_key="par-top",
                created_at=NOW,
            )
            with pytest.raises(IntegrityError):
                async with sessions.begin() as session:
                    session.add(
                        CreditLedger(
                            workspace_id=WS_A,
                            kind=DbLedgerKind.ADJUSTMENT,
                            amount_usd=Decimal("0"),
                        )
                    )

            r2 = await _extra_run(sessions, code_change_id=PR_OPEN)
            r3 = await _extra_run(sessions, code_change_id=PR_CLOSED)
            await _tx(
                sessions,
                store.acquire_hold,
                run_id=RUN_ATTEMPTED,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="fast",
                now=NOW,
            )
            race = await asyncio.gather(
                _tx(
                    sessions,
                    store.acquire_hold,
                    run_id=r2,
                    workspace_id=WS_A,
                    plan_tier=PlanTier.PAYG,
                    engine="fast",
                    now=NOW,
                ),
                _tx(
                    sessions,
                    store.acquire_hold,
                    run_id=r3,
                    workspace_id=WS_A,
                    plan_tier=PlanTier.PAYG,
                    engine="fast",
                    now=NOW,
                ),
            )
            winners = [item for item in race if item is not None]
            assert len(winners) == 1
            winner_run_id = winners[0].run_id

            async with sessions.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state='succeeded' WHERE id=:id"), {"id": RUN_ATTEMPTED}
                )
            await _usage_event(sessions, RUN_ATTEMPTED)
            async with sessions.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state='succeeded' WHERE id=:id"), {"id": RUN_DONE}
                )
            res = await store.catch_up_unsettled_runs(now=NOW + timedelta(minutes=5))
            assert res.inspected_runs == 1 and res.settled_runs == 1
            assert await _ledger_sum(sessions) == Decimal("0.200000")

            released = await release_active_holds_for_disabled_flag(
                store, _uow_factory(sessions, store), now=NOW + timedelta(minutes=6)
            )
            assert released == 1
            async with sessions() as session:
                h_state = await session.scalar(
                    select(BalanceHold.status).where(BalanceHold.run_id == winner_run_id)
                )
            assert h_state == DbBalanceHoldStatus.RELEASED

            # Per-workspace expiry: WS_A commits even if WS_B holds a row lock.
            pa = await _seed_payment(sessions, Decimal("1.000000"), workspace_id=WS_A)
            pb = await _seed_payment(sessions, Decimal("1.000000"), workspace_id=WS_B)
            await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("1.000000"),
                payment_id=pa,
                expires_at=NOW + timedelta(minutes=10),
                idempotency_key="exp-ws-a",
                created_at=NOW,
            )
            await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_B,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("1.000000"),
                payment_id=pb,
                expires_at=NOW + timedelta(minutes=10),
                idempotency_key="exp-ws-b",
                created_at=NOW,
            )
            async with sessions.begin() as blocker:
                await blocker.execute(
                    text("SELECT id FROM workspaces WHERE id = :id FOR UPDATE"), {"id": WS_B}
                )
                exp_task = asyncio.create_task(
                    expire_grants(
                        store,
                        _uow_factory(sessions, store),
                        now=NOW + timedelta(hours=1),
                    )
                )
                await asyncio.sleep(0.2)
                # WS_A's expiry is already committed while WS_B is still locked.
                assert await _ledger_sum(sessions, workspace_id=WS_A) == Decimal("0.200000")
            exp_result = await exp_task
            assert exp_result.expired_grants == 2
            assert await _ledger_sum(sessions, workspace_id=WS_B) == Decimal("0.000000")
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_billing_expiry_preserves_held_portion_until_release(portal_env: Env) -> None:
    """Hourly expiry burns only free remainder; held part expires once released (§5.2)."""

    async def scenario() -> None:
        engine = portal_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        store = SqlAlchemyBillingLedgerStore(sessions)
        try:
            pay = await _seed_payment(sessions, Decimal("1.000000"))
            await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("1.000000"),
                payment_id=pay,
                expires_at=NOW + timedelta(minutes=30),
                idempotency_key="hold-exp",
                created_at=NOW,
            )
            await _tx(
                sessions,
                store.acquire_hold,
                run_id=RUN_ATTEMPTED,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="fast",
                now=NOW,
            )
            later = NOW + timedelta(hours=1)
            first = await expire_grants(store, _uow_factory(sessions, store), now=later)
            assert first.expired_usd == Decimal("0.800000")
            assert await _ledger_sum(sessions) == Decimal("0.200000")

            await store.settle_run(run_id=RUN_ATTEMPTED, outcome="cancelled", now=later)
            second = await expire_grants(
                store, _uow_factory(sessions, store), now=later + timedelta(minutes=1)
            )
            assert second.expired_usd == Decimal("0.200000")
            assert await _ledger_sum(sessions) == Decimal("0.000000")
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_billing_catch_up_refunds_fallback_excess_after_flag_off(portal_env: Env) -> None:
    """A deep run that fell back to fast before flag-off gets the charge above fast ``P`` back."""

    async def scenario() -> None:
        engine = portal_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        store = SqlAlchemyBillingLedgerStore(sessions)
        try:
            pay = await _seed_payment(sessions, Decimal("5.000000"))
            await _tx(
                sessions,
                store.record_grant,
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("5.000000"),
                payment_id=pay,
                expires_at=NOW + timedelta(days=365),
                idempotency_key="fb-top",
                created_at=NOW,
            )
            run_id = await _extra_run(sessions)
            await _tx(
                sessions,
                store.acquire_hold,
                run_id=run_id,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="deep",
                now=NOW,
            )
            await _tx(
                sessions,
                store.fix_run_price_and_update_hold,
                run_id=run_id,
                allowed_changed_lines=100,
                calls_model=True,
                now=NOW,
            )
            usage_id = await _usage_event(sessions, run_id)
            debited = await store.record_call_debit(run_id=run_id, usage_event_id=usage_id, now=NOW)
            hold = await _tx(sessions, store.apply_engine_fallback, run_id=run_id, now=NOW)
            assert hold is not None and debited > hold.price_usd
            await release_active_holds_for_disabled_flag(
                store, _uow_factory(sessions, store), now=NOW
            )
            async with sessions.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state='succeeded' WHERE id=:id"), {"id": run_id}
                )
                await session.execute(
                    text("UPDATE balance_holds SET updated_at=:ts WHERE run_id=:id"),
                    {"id": run_id, "ts": NOW},
                )
            res = await store.catch_up_unsettled_runs(now=NOW + timedelta(minutes=5))
            assert res.settled_runs == 1
            assert await _ledger_sum(sessions) == Decimal("5.000000") - hold.price_usd
        finally:
            await engine.dispose()

    asyncio.run(scenario())
