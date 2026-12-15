"""The spend of rules simulations in PostgreSQL (#311 Part 2): ``usage_events`` without a Run.

Opt-in: ``TEST_DATABASE_URL``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import httpx
import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.pool import NullPool

from alembic import command
from app.bootstrap.llm_gateway import build_simulation_gateway
from app.modules.analytics.infrastructure.usage_ledger import SqlAlchemyUsageLedger, UsageSource
from app.modules.reviews.application.llm import (
    LlmCallFailed,
    LlmErrorCode,
    LlmUsage,
    RunCallContext,
)
from app.modules.reviews.application.policy_snapshot import CallManifest
from app.modules.reviews.application.rules_simulation import (
    RulesSimulation,
    RulesSimulationMode,
    RulesSimulationStatus,
    simulation_call_context,
)
from app.modules.reviews.infrastructure.llm.gateway import GatewayResult, StructuredTask
from app.modules.reviews.infrastructure.llm.settings import LlmSettings, ModelPrice, ModelProfile
from app.modules.reviews.infrastructure.llm.transport import ChatMessage, ResponseSchema
from tests.llm_fakes import completion
from tests.policy_snapshot_fakes import make_policy_snapshot
from tests.portal_postgres import NOW, REPO_A, RUN_DONE, WS_A, Env
from tests.rules_simulation_postgres import store_simulation

pytest_plugins = ("tests.portal_postgres",)

pytestmark = pytest.mark.integration

SIMULATION = UUID("00000000-0000-4000-8000-000000031101")
OTHER_SIMULATION = UUID("00000000-0000-4000-8000-000000031102")
# One call may cost at most 1 000 output tokens at $2 per million and a few input tokens.
PROFILE = ModelProfile(
    provider="router",
    base_url="https://router.test/v1",
    model="primary-model",
    context_window=100_000,
    max_output_tokens=1_000,
    price=ModelPrice(Decimal("1"), Decimal("2")),
    api_keys=("sk-test-1",),
)
# A snapshot-path call, as Part 3 makes it: a run would store its manifest first.
TASK = StructuredTask(
    operation="review",
    messages=(ChatMessage("system", "Review."), ChatMessage("user", "print(1)")),
    schema=ResponseSchema("ok", {"type": "object"}),
    validate=json.loads,
    base_manifest=CallManifest(
        call_id=UUID("00000000-0000-4000-8000-000000031103"),
        run_id=SIMULATION,
        stage="review",
        recovery_kind="none",
        blocks=(),
    ),
    policy_snapshot=make_policy_snapshot(),
)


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


@dataclass
class _SimulationGateway:
    """The production composition over a provider that always answers ``{"ok": true}``."""

    factory: async_sessionmaker[Any]
    requests: list[httpx.Request] = field(default_factory=list)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return completion('{"ok": true}')

    async def call(self) -> GatewayResult:
        simulation = RulesSimulation(
            id=SIMULATION,
            repository_id=REPO_A,
            mode=RulesSimulationMode.CODE,
            path="src/app.py",
            status=RulesSimulationStatus.RUNNING,
            error_code=None,
            created_at=datetime.now(UTC),
            finished_at=None,
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(self._answer)) as client:
            gateway = build_simulation_gateway(
                LlmSettings(primary=PROFILE, fallback=None), client, self.factory
            )
            return await gateway.generate(TASK, simulation_call_context(simulation, WS_A))


async def _run_rows(factory: async_sessionmaker[Any]) -> tuple[int, ...]:
    async with factory() as session:
        counts = await session.execute(
            text(
                "SELECT (SELECT count(*) FROM runs), (SELECT count(*) FROM run_actions), "
                "(SELECT count(*) FROM context_manifests)"
            )
        )
        return tuple(counts.one())


def test_a_simulation_call_leaves_its_spend_and_nothing_of_a_run(
    portal_env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await store_simulation(factory, SIMULATION)
        before = await _run_rows(factory)
        gateway = _SimulationGateway(factory)

        result = await gateway.call()

        assert result.output == {"ok": True}
        assert len(gateway.requests) == 1
        # 10 input tokens at $1 and 5 output tokens at $2 per million.
        assert await _events(factory) == [(None, SIMULATION, WS_A, "review", Decimal("0.000020"))]
        assert await _run_rows(factory) == before

    with caplog.at_level(logging.WARNING):
        _run(portal_env, scenario)
    # The gateway only logs a failed trace write, such as a run action without a Run.
    assert [record.getMessage() for record in caplog.records] == []


@pytest.mark.parametrize(("spent", "called"), [("0.497", True), ("0.499", False)])
def test_a_simulation_spends_at_most_the_fast_run_limit(
    portal_env: Env, spent: str, called: bool
) -> None:
    """$0.50 over the simulation; the spend of a run or of another simulation is not its own."""

    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await store_simulation(factory, SIMULATION)
        await store_simulation(factory, OTHER_SIMULATION, user_id=43)
        simulations = SqlAlchemyUsageLedger(factory, source=UsageSource.RULES_SIMULATION)
        await SqlAlchemyUsageLedger(factory).record(_context(RUN_DONE), _usage("5"))
        await simulations.record(_context(OTHER_SIMULATION), _usage("5"))
        await simulations.record(_context(SIMULATION), _usage(spent))
        gateway = _SimulationGateway(factory)

        if called:
            await gateway.call()
        else:
            with pytest.raises(LlmCallFailed) as refused:
                await gateway.call()
            assert refused.value.error_code is LlmErrorCode.BUDGET_EXCEEDED
        assert len(gateway.requests) == (1 if called else 0)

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
