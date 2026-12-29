"""Setup shared by the PostgreSQL tests of rules simulations (#311), on the portal seed."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Awaitable, Callable, Iterable
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.modules.auth.application.scope import AuthScope
from app.modules.reviews.application.prompt_builder import DEFAULT_BACKEND_V1_CHECKSUM
from app.modules.reviews.application.rules_simulation import CreateRulesSimulation, RulesSimulation
from app.modules.reviews.infrastructure.llm.settings import LlmSettings, ModelPrice, ModelProfile
from app.modules.reviews.infrastructure.rules_simulation_store import (
    SqlAlchemyRulesSimulationUnitOfWork,
)
from tests.portal_postgres import REPO_A, WS_A, Env
from tests.prompt_assets_fakes import _packaged, _seed
from tests.review_prompt_fakes import REPO_ROOT
from tests.rules_simulation_fakes import running_simulation

SIMULATION = UUID("00000000-0000-4000-8000-000000031101")
# One call may cost at most 1 000 output tokens at $2 per million and a few input tokens.
LLM = LlmSettings(
    primary=ModelProfile(
        provider="router",
        base_url="https://router.test/v1",
        model="primary-model",
        context_window=100_000,
        max_output_tokens=1_000,
        price=ModelPrice(Decimal("1"), Decimal("2")),
        api_keys=("sk-test-1",),
    ),
    fallback=None,
)


def run_scenario(env: Env, scenario: Callable[[async_sessionmaker[Any]], Awaitable[None]]) -> None:
    """Run ``scenario`` on one session factory of the seeded schema."""

    async def main() -> None:
        engine = env.engine()
        try:
            await scenario(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()

    asyncio.run(main())


def current_simulation() -> RulesSimulation:
    """``SIMULATION`` of repository A, created now: its deadline is still ahead."""
    return dataclasses.replace(
        running_simulation(), id=SIMULATION, repository_id=REPO_A, created_at=datetime.now(UTC)
    )


async def usage_rows(factory: async_sessionmaker[Any]) -> list[tuple[Any, ...]]:
    """Every ``usage_events`` row: run, simulation, Workspace, operation and cost."""
    async with factory() as session:
        rows = await session.execute(
            text(
                "SELECT run_id, rules_simulation_id, workspace_id, operation, cost_usd "
                "FROM usage_events ORDER BY cost_usd, operation"
            )
        )
        return [tuple(row) for row in rows]


async def run_rows(factory: async_sessionmaker[Any]) -> tuple[int, ...]:
    """How many rows the tables of runs hold; a simulation adds none."""
    async with factory() as session:
        counts = await session.execute(
            text(
                "SELECT (SELECT count(*) FROM runs), (SELECT count(*) FROM run_actions), "
                "(SELECT count(*) FROM context_manifests), (SELECT count(*) FROM findings), "
                "(SELECT count(*) FROM run_policy_snapshots)"
            )
        )
        return tuple(counts.one())


async def store_simulation(
    factory: async_sessionmaker[Any], simulation_id: UUID, *, user_id: int = 42
) -> None:
    """A ``running`` simulation in repository A, as the Part 4 worker will hold it."""
    async with factory.begin() as session:
        await session.execute(
            text(
                "INSERT INTO github_user_profiles (id, login, name) VALUES (:id, 'u', 'u') "
                "ON CONFLICT (id) DO NOTHING"
            ),
            {"id": user_id},
        )
        await session.execute(
            text(
                "INSERT INTO rules_simulations (id, repository_id, github_user_id, mode, path, "
                "content, rules_md, status, created_at) VALUES (:id, :repo, :user, 'code', "
                "'src/app.py', 'print(1)', '', 'running', now())"
            ),
            {"id": simulation_id, "repo": REPO_A, "user": user_id},
        )


def create_use_case(
    factory: async_sessionmaker[Any], scope: AuthScope, at: datetime
) -> CreateRulesSimulation:
    """``CreateRulesSimulation`` of the caller on the real store, at the time ``at``."""
    return CreateRulesSimulation(
        partial(SqlAlchemyRulesSimulationUnitOfWork, factory, scope), now=lambda: at
    )


async def add_bob(factory: async_sessionmaker[Any]) -> None:
    """User 43 sees repository A, as user 42 does."""
    async with factory() as session:
        await session.execute(
            text("INSERT INTO github_user_profiles (id, login, name) VALUES (43, 'bob', 'bob')")
        )
        await session.execute(
            text(
                "INSERT INTO github_user_workspace_access (github_user_id, workspace_id) "
                "VALUES (43, :ws)"
            ),
            {"ws": WS_A},
        )
        await session.execute(
            text(
                "INSERT INTO github_user_repository_access (github_user_id, "
                "provider_installation_id, repository_external_id) "
                "SELECT 43, provider_installation_id, external_id FROM repositories WHERE id = :id"
            ),
            {"id": REPO_A},
        )
        await session.commit()


async def store_failed_simulations(
    factory: async_sessionmaker[Any],
    created: Iterable[datetime],
    *,
    user_id: int = 42,
    repository_id: UUID = REPO_A,
) -> None:
    """A ``failed`` simulation of ``user_id`` for each time of ``created``."""
    async with factory.begin() as session:
        await session.execute(
            text(
                "INSERT INTO github_user_profiles (id, login, name) VALUES (:id, 'u', 'u') "
                "ON CONFLICT (id) DO NOTHING"
            ),
            {"id": user_id},
        )
        await session.execute(
            text(
                "INSERT INTO rules_simulations (id, repository_id, github_user_id, mode, path, "
                "content, rules_md, status, error_code, created_at, finished_at) VALUES "
                "(gen_random_uuid(), :repo, :user, 'code', 'src/app.py', 'print(1)', '', "
                "'failed', 'internal_error', :at, :at)"
            ),
            [{"repo": repository_id, "user": user_id, "at": at} for at in created],
        )


async def seed_stand(factory: async_sessionmaker[Any]) -> None:
    """The packaged prompts, their newest versions active, and the default backend rules."""
    await _seed(factory, _packaged())
    defaults = json.loads(
        (REPO_ROOT / "review" / "rules" / "default-backend.v1.json").read_text("utf-8")
    )
    async with factory.begin() as session:
        await session.execute(
            text("UPDATE rule_versions SET rules = CAST(:rules AS jsonb), checksum = :checksum"),
            {"rules": json.dumps(defaults["rules"]), "checksum": DEFAULT_BACKEND_V1_CHECKSUM},
        )
