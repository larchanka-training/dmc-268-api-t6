"""PostgreSQL integration tests for billing ledger, holds, expiry, and catch-up (#371 Part 1)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.infrastructure.db.enums import (
    BalanceHoldStatus,
    LedgerKind,
    PaymentStatus,
    WithdrawalAttemptStatus,
)
from app.modules.analytics.infrastructure.usage_ledger import SqlAlchemyUsageLedger
from app.modules.billing.domain.pricing import PlanTier
from app.modules.billing.infrastructure.ledger_store import SqlAlchemyBillingLedgerStore
from app.modules.billing.infrastructure.models import BalanceHold, CreditLedger, Payment
from app.modules.reviews.application.llm import LlmUsage, RunCallContext
from tests.portal_postgres import PR_CLOSED, PR_OPEN, RUN_ATTEMPTED, RUN_DONE, WS_A, Env

pytest_plugins = ("tests.portal_postgres",)
pytestmark = pytest.mark.integration

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)


async def _seed_payment(sessions: async_sessionmaker[AsyncSession], amount: Decimal) -> UUID:
    payment_id = uuid4()
    async with sessions.begin() as session:
        session.add(
            Payment(
                id=payment_id,
                workspace_id=WS_A,
                provider="stripe",
                provider_payment_id=f"pi_{payment_id.hex}",
                amount_usd=amount,
                status=PaymentStatus.PAID,
                paid_at=NOW,
            )
        )
    return payment_id


async def _ledger_sum(sessions: async_sessionmaker[AsyncSession]) -> Decimal:
    async with sessions() as session:
        total = await session.scalar(
            select(func.coalesce(func.sum(CreditLedger.amount_usd), 0)).where(
                CreditLedger.workspace_id == WS_A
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


def test_billing_split_debit_rounding_settlement_and_idempotency(portal_env: Env) -> None:
    """Split debit across sub+top_up, 25% rounding, settlement remainder, and idempotency."""

    async def scenario() -> None:
        engine = portal_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        store = SqlAlchemyBillingLedgerStore(sessions)
        try:
            pay = await _seed_payment(sessions, Decimal("0.100000"))
            sub = await store.record_grant(
                workspace_id=WS_A,
                kind=LedgerKind.SUBSCRIPTION_GRANT,
                amount_usd=Decimal("0.050000"),
                expires_at=NOW + timedelta(days=30),
                idempotency_key="sub-1",
                created_at=NOW,
            )
            top = await store.record_grant(
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("0.100000"),
                payment_id=pay,
                expires_at=NOW + timedelta(days=365),
                idempotency_key="top-1",
                created_at=NOW,
            )
            assert sub is not None and top is not None

            hold = await store.acquire_hold(
                run_id=RUN_ATTEMPTED,
                workspace_id=WS_A,
                plan_tier=PlanTier.STARTER,
                engine="fast",
                now=NOW,
            )
            assert hold is not None
            # Repeated claim returns the same hold without creating another.
            repeat_hold = await store.acquire_hold(
                run_id=RUN_ATTEMPTED,
                workspace_id=WS_A,
                plan_tier=PlanTier.STARTER,
                engine="fast",
                now=NOW,
            )
            assert repeat_hold == hold

            fixed = await store.fix_run_price_and_update_hold(
                run_id=RUN_ATTEMPTED,
                allowed_changed_lines=100,
                calls_model=True,
                now=NOW,
            )
            assert fixed is not None and fixed.price_usd == Decimal("0.135714")

            u1 = await _usage_event(sessions, RUN_ATTEMPTED)
            u2 = await _usage_event(sessions, RUN_ATTEMPTED)
            d1 = await store.record_call_debit(run_id=RUN_ATTEMPTED, usage_event_id=u1, now=NOW)
            # Duplicate call debit is a no-op.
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
            # Re-settling does not double charge.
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


def test_billing_fallback_refund_and_failed_reversal_on_expired_grant(portal_env: Env) -> None:
    """Deep->fast refunds excess on succeeded/cancelled/skipped; failed reverses & expires."""

    async def scenario() -> None:
        engine = portal_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        store = SqlAlchemyBillingLedgerStore(sessions)
        try:
            pay = await _seed_payment(sessions, Decimal("5.000000"))
            grant = await store.record_grant(
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("5.000000"),
                payment_id=pay,
                expires_at=NOW + timedelta(hours=1),
                idempotency_key="exp-grant",
                created_at=NOW,
            )
            assert grant is not None

            await store.acquire_hold(
                run_id=RUN_ATTEMPTED,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="deep",
                now=NOW,
            )
            await store.fix_run_price_and_update_hold(
                run_id=RUN_ATTEMPTED, allowed_changed_lines=500, calls_model=True, now=NOW
            )
            # Two deep calls at 25% of $1.00 = $0.50 charged.
            for _ in range(2):
                ue = await _usage_event(sessions, RUN_ATTEMPTED)
                await store.record_call_debit(run_id=RUN_ATTEMPTED, usage_event_id=ue, now=NOW)
            # Fallback to fast ($0.20): settling refunds $0.30 excess.
            await store.apply_engine_fallback(run_id=RUN_ATTEMPTED, now=NOW)
            assert await store.settle_run(
                run_id=RUN_ATTEMPTED, outcome="cancelled", now=NOW
            ) == Decimal("0.200000")
            assert await _ledger_sum(sessions) == Decimal("4.800000")

            # Second run fails after the grant expires -> reversal returns & immediately expires.
            r2 = await _extra_run(sessions)
            await store.acquire_hold(
                run_id=r2, workspace_id=WS_A, plan_tier=PlanTier.PAYG, engine="fast", now=NOW
            )
            await store.fix_run_price_and_update_hold(
                run_id=r2, allowed_changed_lines=100, calls_model=True, now=NOW
            )
            ue2 = await _usage_event(sessions, r2)
            await store.record_call_debit(run_id=r2, usage_event_id=ue2, now=NOW)
            after_expiry = NOW + timedelta(hours=2)
            assert await store.settle_run(run_id=r2, outcome="failed", now=after_expiry) == Decimal(
                "0.000000"
            )
            # Unspent grant expired on its own when free remainder is swept.
            await store.expire_grants(now=after_expiry)
            assert await _ledger_sum(sessions) == Decimal("0.000000")
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_billing_dispute_won_and_debt_payoff_and_withdrawal_freeze(portal_env: Env) -> None:
    """Expired dispute offsets unused expiry; won reverses both; withdrawal stays frozen."""

    async def scenario() -> None:
        engine = portal_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        store = SqlAlchemyBillingLedgerStore(sessions)
        try:
            p1 = await _seed_payment(sessions, Decimal("10.000000"))
            g1 = await store.record_grant(
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("10.000000"),
                payment_id=p1,
                expires_at=NOW + timedelta(hours=1),
                idempotency_key="g1",
                created_at=NOW,
            )
            assert g1 is not None
            # Spend $1.00, let remaining $9.00 expire.
            await store.acquire_hold(
                run_id=RUN_ATTEMPTED,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="deep",
                now=NOW,
            )
            await store.fix_run_price_and_update_hold(
                run_id=RUN_ATTEMPTED, allowed_changed_lines=100, calls_model=True, now=NOW
            )
            await _usage_event(sessions, RUN_ATTEMPTED)
            await store.settle_run(run_id=RUN_ATTEMPTED, outcome="succeeded", now=NOW)
            later = NOW + timedelta(hours=2)
            exp = await store.expire_grants(now=later)
            assert exp.expired_usd == Decimal("9.000000")
            assert await _ledger_sum(sessions) == Decimal("0.000000")

            # Dispute $10 on expired grant -> debt is only -$1 (spent part).
            await store.record_dispute(
                grant_id=g1, amount_usd=Decimal("10.000000"), idempotency_key="dp-1", now=later
            )
            assert await _ledger_sum(sessions) == Decimal("-1.000000")
            # Won dispute reverses both dispute and expired offset rows.
            await store.resolve_dispute_won(grant_id=g1, dispute_idempotency_key="dp-1", now=later)
            assert await _ledger_sum(sessions) == Decimal("0.000000")

            # New refund leaves -$1 debt; promo does NOT pay it off; top_up DOES.
            await store.record_refund(
                grant_id=g1, amount_usd=Decimal("10.000000"), idempotency_key="rf-1", now=later
            )
            assert await _ledger_sum(sessions) == Decimal("-1.000000")
            await store.record_grant(
                workspace_id=WS_A,
                kind=LedgerKind.PROMO,
                amount_usd=Decimal("5.000000"),
                expires_at=later + timedelta(days=30),
                idempotency_key="promo-1",
                created_at=later,
            )
            bal_after_promo = await store.get_balance(WS_A, now=later)
            assert bal_after_promo.debt_usd == Decimal("-1.000000")
            assert bal_after_promo.available_fast_usd == Decimal("4.000000")
            assert bal_after_promo.available_deep_usd == Decimal("-1.000000")

            p2 = await _seed_payment(sessions, Decimal("4.000000"))
            g2 = await store.record_grant(
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("4.000000"),
                payment_id=p2,
                expires_at=later + timedelta(days=365),
                idempotency_key="g2",
                created_at=later,
            )
            assert g2 is not None
            bal_after_topup = await store.get_balance(WS_A, now=later)
            assert bal_after_topup.debt_usd == Decimal("0.000000")
            assert bal_after_topup.available_deep_usd == Decimal("3.000000")

            # Withdrawal freezes g2 even after refund.failed returns funds to it.
            attempt = await store.create_withdrawal_attempt(
                grant_id=g2,
                retained_used_usd=Decimal("0"),
                refund_amount_usd=Decimal("3.000000"),
                payment_id=p2,
                status=WithdrawalAttemptStatus.PENDING,
                now=later,
            )
            assert (await store.get_balance(WS_A, now=later)).available_deep_usd == Decimal(
                "0.000000"
            )
            await store.record_withdrawal_refund_failed(
                attempt_id=attempt.id,
                failed_amount_usd=Decimal("3.000000"),
                failure_reason="expired_or_canceled_card",
                now=later,
            )
            assert (await store.get_balance(WS_A, now=later)).available_deep_usd == Decimal(
                "0.000000"
            )
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_billing_parallel_debits_catch_up_and_disable_flag(portal_env: Env) -> None:
    """Concurrent runs serialize cleanly; catch-up settles only held runs; flag release works."""

    async def scenario() -> None:
        engine = portal_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        store = SqlAlchemyBillingLedgerStore(sessions)
        try:
            pay = await _seed_payment(sessions, Decimal("0.400000"))
            await store.record_grant(
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("0.400000"),
                payment_id=pay,
                expires_at=NOW + timedelta(days=365),
                idempotency_key="par-top",
                created_at=NOW,
            )
            # Zero row check constraint rejects amount_usd = 0.
            with pytest.raises(IntegrityError):
                async with sessions.begin() as session:
                    session.add(
                        CreditLedger(
                            workspace_id=WS_A,
                            kind=LedgerKind.ADJUSTMENT,
                            amount_usd=Decimal("0"),
                        )
                    )

            r2 = await _extra_run(sessions, code_change_id=PR_OPEN)
            r3 = await _extra_run(sessions, code_change_id=PR_CLOSED)
            first_hold = await store.acquire_hold(
                run_id=RUN_ATTEMPTED,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="fast",
                now=NOW,
            )
            assert first_hold is not None
            race = await asyncio.gather(
                store.acquire_hold(
                    run_id=r2, workspace_id=WS_A, plan_tier=PlanTier.PAYG, engine="fast", now=NOW
                ),
                store.acquire_hold(
                    run_id=r3, workspace_id=WS_A, plan_tier=PlanTier.PAYG, engine="fast", now=NOW
                ),
            )
            winners = [item for item in race if item is not None]
            assert len(winners) == 1
            winner_run_id = winners[0].run_id

            # One run finished terminal with an active hold older than 2 min -> catch-up settles.
            async with sessions.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state='succeeded' WHERE id=:id"), {"id": RUN_ATTEMPTED}
                )
            await _usage_event(sessions, RUN_ATTEMPTED)
            # RUN_DONE has no hold -> catch-up ignores it.
            async with sessions.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state='succeeded' WHERE id=:id"), {"id": RUN_DONE}
                )
            res = await store.catch_up_unsettled_runs(now=NOW + timedelta(minutes=5))
            assert res.inspected_runs == 1 and res.settled_runs == 1
            assert await _ledger_sum(sessions) == Decimal("0.200000")

            # Flag turned off releases remaining active holds without extra charge.
            released = await store.release_active_holds_for_disabled_flag(
                now=NOW + timedelta(minutes=6)
            )
            assert released == 1
            assert await _ledger_sum(sessions) == Decimal("0.200000")
            async with sessions() as session:
                h_state = await session.scalar(
                    select(BalanceHold.status).where(BalanceHold.run_id == winner_run_id)
                )
            assert h_state == BalanceHoldStatus.RELEASED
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
            await store.record_grant(
                workspace_id=WS_A,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("1.000000"),
                payment_id=pay,
                expires_at=NOW + timedelta(minutes=30),
                idempotency_key="hold-exp",
                created_at=NOW,
            )
            await store.acquire_hold(
                run_id=RUN_ATTEMPTED,
                workspace_id=WS_A,
                plan_tier=PlanTier.PAYG,
                engine="fast",
                now=NOW,
            )
            later = NOW + timedelta(hours=1)
            first = await store.expire_grants(now=later)
            assert first.expired_usd == Decimal("0.800000")
            assert await _ledger_sum(sessions) == Decimal("0.200000")

            await store.settle_run(run_id=RUN_ATTEMPTED, outcome="cancelled", now=later)
            second = await store.expire_grants(now=later + timedelta(minutes=1))
            assert second.expired_usd == Decimal("0.200000")
            assert await _ledger_sum(sessions) == Decimal("0.000000")
        finally:
            await engine.dispose()

    asyncio.run(scenario())
