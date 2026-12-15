"""The spend of rules simulations in PostgreSQL (#311 Part 2): ``usage_events`` without a Run.

Opt-in: ``TEST_DATABASE_URL``.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.pool import NullPool

from alembic import command
from app.modules.analytics.infrastructure.usage_ledger import SqlAlchemyUsageLedger, UsageSource
from app.modules.reviews.application.llm import LlmUsage, RunCallContext
from tests.portal_postgres import NOW, RUN_DONE, WS_A, Env
from tests.rules_simulation_postgres import store_simulation

pytest_plugins = ("tests.portal_postgres",)

pytestmark = pytest.mark.integration

SIMULATION = UUID("00000000-0000-4000-8000-000000031101")
OTHER_SIMULATION = UUID("00000000-0000-4000-8000-000000031102")


def _usage(cost: str) -> LlmUsage:
    return LlmUsage("eurouter", "gpt-4.1-mini-2025-04-14", "review", 100, 10, 0, Decimal(cost))


def _context(owner_id: UUID) -> RunCallContext:
    return RunCallContext(owner_id, WS_A, 1, "fast", NOW)


def _run(env: Env, scenario: Callable[[async_sessionmaker[Any]], Awaitable[None]]) -> None:
    async def main() -> None:
        engine = env.engine()
        try:
            await scenario(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()

    asyncio.run(main())


async def _events(factory: async_sessionmaker[Any]) -> list[tuple[Any, ...]]:
    async with factory() as session:
        rows = await session.execute(
            text(
                "SELECT run_id, rules_simulation_id, workspace_id, operation, cost_usd "
                "FROM usage_events ORDER BY cost_usd"
            )
        )
        return [tuple(row) for row in rows]


def test_a_simulation_ledger_names_the_simulation_and_the_run_ledger_the_run(
    portal_env: Env,
) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await store_simulation(factory, SIMULATION)
        runs = SqlAlchemyUsageLedger(factory)
        simulations = SqlAlchemyUsageLedger(factory, source=UsageSource.RULES_SIMULATION)

        await runs.record(_context(RUN_DONE), _usage("0.01"))
        await simulations.record(_context(SIMULATION), _usage("0.02"))
        await simulations.record(_context(SIMULATION), _usage("0.03"))

        assert await _events(factory) == [
            (RUN_DONE, None, WS_A, "review", Decimal("0.010000")),
            (None, SIMULATION, WS_A, "review", Decimal("0.020000")),
            (None, SIMULATION, WS_A, "review", Decimal("0.030000")),
        ]
        assert await simulations.run_cost_usd(SIMULATION) == Decimal("0.05")
        assert await simulations.run_cost_usd(OTHER_SIMULATION) == 0
        assert await simulations.run_cost_usd(RUN_DONE) == 0
        assert await runs.run_cost_usd(RUN_DONE) == Decimal("0.01")
        assert await runs.run_cost_usd(SIMULATION) == 0

    _run(portal_env, scenario)


def test_a_downgrade_refuses_while_simulation_spend_remains(portal_env: Env) -> None:
    """The ledger is insert-only: a downgrade never deletes spend on its own."""

    async def spend(factory: async_sessionmaker[Any]) -> None:
        await store_simulation(factory, SIMULATION)
        ledger = SqlAlchemyUsageLedger(factory, source=UsageSource.RULES_SIMULATION)
        await ledger.record(_context(SIMULATION), _usage("0.02"))
        await SqlAlchemyUsageLedger(factory).record(_context(RUN_DONE), _usage("0.01"))

    _run(portal_env, spend)
    engine = create_engine(portal_env.database_url, poolclass=NullPool)
    config = Config("alembic.ini")
    try:
        with engine.connect() as connection:
            connection.execute(text(f'SET search_path TO "{portal_env.schema}"'))
            connection.commit()
            config.attributes["connection"] = connection
            with pytest.raises(RuntimeError, match="holds spend of rules simulations"):
                command.downgrade(config, "20261110_0072")
            connection.rollback()
            connection.execute(text("DELETE FROM usage_events WHERE run_id IS NULL"))
            connection.commit()

            command.downgrade(config, "20261110_0072")

            kept = connection.execute(text("SELECT run_id, cost_usd FROM usage_events")).all()
    finally:
        engine.dispose()
    assert [tuple(row) for row in kept] == [(RUN_DONE, Decimal("0.010000"))]
