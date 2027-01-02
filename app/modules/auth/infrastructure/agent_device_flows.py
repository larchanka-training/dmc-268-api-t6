"""Durable, one-use GitHub device flow reservations."""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import case, delete, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.modules.auth.application.agent_device_access import (
    DeviceFlow,
    DevicePollTooSoon,
    DeviceStartRateLimited,
    DeviceStartRateLimitPolicy,
)
from app.modules.auth.infrastructure.models import (
    AuthAgentDeviceFlow,
    AuthAgentDeviceStartRateLimit,
)


class SqlAlchemyDeviceFlowStore:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, flow: DeviceFlow, at: datetime) -> None:
        await self._session.execute(
            delete(AuthAgentDeviceFlow).where(AuthAgentDeviceFlow.expires_at < at)
        )
        self._session.add(
            AuthAgentDeviceFlow(
                code_hash=flow.code_hash,
                repository=flow.repository,
                expires_at=flow.expires_at,
                interval=flow.interval,
                next_poll_at=flow.next_poll_at,
            )
        )
        await self._session.flush()

    async def reserve(self, code_hash: str, at: datetime) -> DeviceFlow | None:
        row = await self._session.scalar(
            select(AuthAgentDeviceFlow)
            .where(AuthAgentDeviceFlow.code_hash == code_hash)
            .with_for_update()
        )
        if row is None or row.expires_at <= at or row.completed_at is not None:
            return None
        if row.next_poll_at > at:
            raise DevicePollTooSoon(max(1, math.ceil((row.next_poll_at - at).total_seconds())))
        flow = DeviceFlow(
            row.code_hash,
            row.repository,
            row.expires_at,
            row.interval,
            row.next_poll_at,
            row.completed_at,
        )
        row.next_poll_at = at + timedelta(seconds=row.interval)
        await self._session.flush()
        return flow

    async def slow_down(self, code_hash: str, interval: int, at: datetime) -> None:
        row = await self._session.scalar(
            select(AuthAgentDeviceFlow)
            .where(AuthAgentDeviceFlow.code_hash == code_hash)
            .with_for_update()
        )
        if row is not None and row.completed_at is None:
            row.interval = interval
            row.next_poll_at = at + timedelta(seconds=row.interval)
            await self._session.flush()

    async def complete(self, code_hash: str, at: datetime) -> bool:
        row = await self._session.scalar(
            select(AuthAgentDeviceFlow)
            .where(AuthAgentDeviceFlow.code_hash == code_hash)
            .with_for_update()
        )
        if row is None or row.completed_at is not None or row.expires_at <= at:
            return False
        row.completed_at = at
        await self._session.flush()
        return True


class SqlAlchemyDeviceFlowUnitOfWork(SqlAlchemyUnitOfWork):
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        super().__init__(session_factory)

    @property
    def flows_store(self) -> SqlAlchemyDeviceFlowStore:
        return SqlAlchemyDeviceFlowStore(self.session)


def _client_bucket_key(client_key: str) -> str:
    digest = hashlib.sha256(client_key.encode("utf-8")).hexdigest()
    return f"ip:{digest}"


async def _consume_bucket(
    session: AsyncSession,
    *,
    bucket_key: str,
    limit: int,
    window: timedelta,
    at: datetime,
) -> int | None:
    """Atomically advance one fixed-window bucket; return Retry-After seconds if exceeded."""
    cutoff = at - window
    table = AuthAgentDeviceStartRateLimit
    stmt = (
        insert(table)
        .values(bucket_key=bucket_key, window_start=at, attempts=1, updated_at=at)
        .on_conflict_do_update(
            index_elements=[table.bucket_key],
            set_={
                "window_start": case(
                    (table.window_start <= cutoff, at),
                    else_=table.window_start,
                ),
                "attempts": case(
                    (table.window_start <= cutoff, 1),
                    else_=func.least(table.attempts + 1, limit + 1),
                ),
                "updated_at": at,
            },
        )
        .returning(table.window_start, table.attempts)
    )
    window_start, attempts = (await session.execute(stmt)).one()
    if attempts <= limit:
        return None
    remaining = float((window_start + window - at).total_seconds())
    return max(1, math.ceil(remaining))


class SqlAlchemyDeviceStartRateLimiter:
    """PostgreSQL-backed fixed-window limiter shared across all portal-api replicas (#602)."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        policy: DeviceStartRateLimitPolicy | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._session_factory = session_factory
        self._policy = policy if policy is not None else DeviceStartRateLimitPolicy()
        self._now = now

    async def consume(self, client_key: str) -> None:
        at = self._now()
        window = timedelta(seconds=self._policy.window_seconds)
        async with self._session_factory() as session, session.begin():
            await session.execute(
                delete(AuthAgentDeviceStartRateLimit).where(
                    AuthAgentDeviceStartRateLimit.window_start <= at - window * 2
                )
            )
            client_retry = await _consume_bucket(
                session,
                bucket_key=_client_bucket_key(client_key),
                limit=self._policy.per_client_limit,
                window=window,
                at=at,
            )
            if client_retry is not None:
                retry_after: int | None = client_retry
            else:
                retry_after = await _consume_bucket(
                    session,
                    bucket_key="global",
                    limit=self._policy.global_limit,
                    window=window,
                    at=at,
                )
        if retry_after is not None:
            raise DeviceStartRateLimited(retry_after)
