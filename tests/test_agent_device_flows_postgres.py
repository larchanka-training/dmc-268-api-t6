"""Opt-in PostgreSQL proof that polling intervals and one-use codes persist."""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.modules.auth.application.agent_device_access import (
    DeviceFlow,
    DevicePollTooSoon,
    DeviceStartRateLimited,
    DeviceStartRateLimitPolicy,
)
from app.modules.auth.infrastructure.agent_device_flows import (
    SqlAlchemyDeviceFlowUnitOfWork,
    SqlAlchemyDeviceStartRateLimiter,
)
from app.modules.auth.infrastructure.models import (
    AuthAgentDeviceFlow,
    AuthAgentDeviceStartRateLimit,
)
from tests.portal_postgres import Env

pytest_plugins = ("tests.portal_postgres",)


@pytest.mark.integration
def test_device_flow_reservation_and_completion_are_durable(portal_env: Env) -> None:
    engine = portal_env.engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    code_hash = hashlib.sha256(b"device-code").hexdigest()

    async def exercise() -> None:
        async with SqlAlchemyDeviceFlowUnitOfWork(factory) as uow:
            await uow.flows_store.create(
                DeviceFlow(
                    code_hash,
                    "octo/a",
                    now + timedelta(minutes=15),
                    5,
                    now + timedelta(seconds=5),
                ),
                now,
            )
            await uow.commit()
        async with SqlAlchemyDeviceFlowUnitOfWork(factory) as uow:
            with pytest.raises(DevicePollTooSoon):
                await uow.flows_store.reserve(code_hash, now)
        async with SqlAlchemyDeviceFlowUnitOfWork(factory) as uow:
            flow = await uow.flows_store.reserve(code_hash, now + timedelta(seconds=5))
            assert flow is not None and flow.repository == "octo/a"
            await uow.commit()
        async with SqlAlchemyDeviceFlowUnitOfWork(factory) as uow:
            assert await uow.flows_store.complete(code_hash, now + timedelta(seconds=6))
            await uow.commit()
        async with SqlAlchemyDeviceFlowUnitOfWork(factory) as uow:
            assert not await uow.flows_store.complete(code_hash, now + timedelta(seconds=7))
        async with SqlAlchemyDeviceFlowUnitOfWork(factory) as uow:
            assert await uow.flows_store.reserve(code_hash, now + timedelta(seconds=10)) is None
        async with SqlAlchemyDeviceFlowUnitOfWork(factory) as uow:
            await uow.flows_store.create(
                DeviceFlow(
                    "e" * 64,
                    "octo/a",
                    now - timedelta(seconds=1),
                    5,
                    now - timedelta(seconds=6),
                ),
                now,
            )
            await uow.commit()
        async with SqlAlchemyDeviceFlowUnitOfWork(factory) as uow:
            await uow.flows_store.create(
                DeviceFlow(
                    "f" * 64,
                    "octo/a",
                    now + timedelta(minutes=15),
                    5,
                    now + timedelta(seconds=5),
                ),
                now,
            )
            await uow.commit()
        async with factory() as session:
            assert await session.scalar(select(func.count(AuthAgentDeviceFlow.code_hash))) == 2

    try:
        asyncio.run(exercise())
    finally:
        asyncio.run(engine.dispose())


@pytest.mark.integration
def test_device_start_rate_limiter_enforces_shared_limits_and_recovers_after_window(
    portal_env: Env,
) -> None:
    engine = portal_env.engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    clock = [datetime(2027, 1, 2, 12, 0, tzinfo=UTC)]
    policy = DeviceStartRateLimitPolicy(per_client_limit=2, global_limit=3, window_seconds=60)
    # Two independent instances share PostgreSQL state (mirrors multiple portal-api workers).
    worker_a = SqlAlchemyDeviceStartRateLimiter(factory, policy=policy, now=lambda: clock[0])
    worker_b = SqlAlchemyDeviceStartRateLimiter(factory, policy=policy, now=lambda: clock[0])

    async def exercise() -> None:
        await worker_a.consume("203.0.113.1")
        await worker_b.consume("203.0.113.1")
        with pytest.raises(DeviceStartRateLimited) as per_ip:
            await worker_a.consume("203.0.113.1")
        assert per_ip.value.retry_after == 60

        # A different client still succeeds until the shared global bucket fills (3 total).
        await worker_b.consume("203.0.113.2")
        with pytest.raises(DeviceStartRateLimited) as global_exc:
            await worker_a.consume("203.0.113.3")
        assert global_exc.value.retry_after == 60

        # Raw client IPs are hashed, never stored directly.
        async with factory() as session:
            keys = list(await session.scalars(select(AuthAgentDeviceStartRateLimit.bucket_key)))
        assert "203.0.113.1" not in " ".join(keys)
        assert "global" in keys

        # After the window elapses, legitimate device starts work again.
        clock[0] = clock[0] + timedelta(seconds=61)
        await worker_a.consume("203.0.113.1")

        # After 2x window, stale client buckets are pruned on the next check.
        clock[0] = clock[0] + timedelta(seconds=121)
        await worker_b.consume("203.0.113.9")
        async with factory() as session:
            remaining = list(
                await session.scalars(select(AuthAgentDeviceStartRateLimit.bucket_key))
            )
        assert len(remaining) == 2 and "global" in remaining

    try:
        asyncio.run(exercise())
    finally:
        asyncio.run(engine.dispose())
