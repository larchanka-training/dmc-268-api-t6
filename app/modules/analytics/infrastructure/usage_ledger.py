"""Insert-only ``usage_events`` (Р-8) behind the gateway's ``UsageLedger`` port."""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.analytics.infrastructure.models import UsageEvent
from app.modules.reviews.application.llm import LlmUsage, RunCallContext


class UsageSource(StrEnum):
    """What the gateway spends for: whose id a ledger takes as ``run_id`` (#311)."""

    RUN = "run"
    RULES_SIMULATION = "rules_simulation"


class SqlAlchemyUsageLedger:
    """Each write is its own short transaction, made after the provider call returned.

    A ledger serves one source. An id of the other source sums to zero and cannot be
    recorded: its foreign key points at the other table.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        source: UsageSource = UsageSource.RUN,
    ) -> None:
        self._session_factory = session_factory
        self._owner = (
            UsageEvent.run_id if source is UsageSource.RUN else UsageEvent.rules_simulation_id
        )

    async def run_cost_usd(self, run_id: UUID) -> Decimal:
        async with self._session_factory() as session:
            total = await session.scalar(
                select(func.coalesce(func.sum(UsageEvent.cost_usd), 0)).where(self._owner == run_id)
            )
        # Through str: a driver or dialect returning float must not leak binary noise.
        return Decimal(str(total or 0))

    async def record(self, context: RunCallContext, usage: LlmUsage) -> UUID:
        event_id = uuid4()
        async with self._session_factory.begin() as session:
            session.add(
                UsageEvent(
                    id=event_id,
                    **{self._owner.key: context.run_id},
                    workspace_id=context.workspace_id,
                    provider=usage.provider[:50],
                    model=usage.model[:100],
                    operation=usage.operation[:50],
                    tokens_in=usage.tokens_in,
                    tokens_out=usage.tokens_out,
                    cache_read_tokens=usage.cache_read_tokens,
                    cost_usd=usage.cost_usd,
                )
            )
        return event_id
