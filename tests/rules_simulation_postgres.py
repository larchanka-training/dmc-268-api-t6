"""Setup shared by the PostgreSQL tests of rules simulations (#311), on the portal seed."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from tests.portal_postgres import REPO_A, Env

SIMULATION = UUID("00000000-0000-4000-8000-000000031101")


def run_scenario(env: Env, scenario: Callable[[async_sessionmaker[Any]], Awaitable[None]]) -> None:
    """Run ``scenario`` on one session factory of the seeded schema."""

    async def main() -> None:
        engine = env.engine()
        try:
            await scenario(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()

    asyncio.run(main())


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
