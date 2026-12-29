"""PostgreSQL proof of the windows that limit how often simulations start (#311 Part 6)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.modules.auth.application.scope import AuthScope
from app.modules.reviews.application.rules_simulation import (
    CreateRulesSimulation,
    RulesSimulationMode,
    RulesSimulationRateLimited,
    RulesSimulationRequest,
)
from app.modules.reviews.infrastructure.rules_simulation_store import (
    SqlAlchemyRulesSimulationUnitOfWork,
)
from tests.portal_postgres import REPO_A, REPO_B, WS_A, Env
from tests.rules_simulation_postgres import (
    SIMULATION,
    add_bob,
    run_scenario,
    store_failed_simulations,
)

pytest_plugins = ("tests.portal_postgres",)

pytestmark = pytest.mark.integration

_ALICE = AuthScope(42, (WS_A,))
_BOB = AuthScope(43, (WS_A,))
_NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
_REQUEST = RulesSimulationRequest(
    repository_id=REPO_A,
    mode=RulesSimulationMode.CODE,
    path="src/app.py",
    content="print(1)\n",
    rules_md="",
)


def _create(factory: async_sessionmaker[Any], scope: AuthScope) -> CreateRulesSimulation:
    return CreateRulesSimulation(
        partial(SqlAlchemyRulesSimulationUnitOfWork, factory, scope), now=lambda: _NOW
    )


def _ago(*minutes: int) -> list[datetime]:
    return [_NOW - timedelta(minutes=age) for age in minutes]


async def _count(factory: async_sessionmaker[Any]) -> int:
    async with factory() as session:
        return int(await session.scalar(text("SELECT count(*) FROM rules_simulations")) or 0)


@pytest.mark.parametrize(
    ("in_the_other_repository", "retry_after"),
    [([60, 52, 45, 40, 35], None), ([60, 52, 45, 40, 35, 30], 480)],
    ids=["the-10th", "the-11th"],
)
def test_the_window_of_a_user_spans_repositories_the_user_no_longer_sees(
    portal_env: Env, in_the_other_repository: list[int], retry_after: int | None
) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await store_failed_simulations(
            factory, _ago(*in_the_other_repository), repository_id=REPO_B
        )
        await store_failed_simulations(factory, _ago(5, 4, 3, 2, 1))
        await store_failed_simulations(factory, _ago(*range(1, 11)), user_id=44)
        stored = await _count(factory)

        if retry_after is None:
            assert await _create(factory, _ALICE).execute(_REQUEST) is not None
            assert await _count(factory) == stored + 1
        else:
            with pytest.raises(RulesSimulationRateLimited) as caught:
                await _create(factory, _ALICE).execute(_REQUEST)
            assert caught.value.retry_after == retry_after
            assert await _count(factory) == stored

    run_scenario(portal_env, scenario)


@pytest.mark.parametrize(
    ("of_another_user", "retry_after"),
    [([60, 50, *range(1, 14)], None), ([60, 50, *range(1, 15)], 600)],
    ids=["the-20th", "the-21st"],
)
def test_the_window_of_a_repository_counts_every_user_of_it(
    portal_env: Env, of_another_user: list[int], retry_after: int | None
) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await store_failed_simulations(factory, _ago(*of_another_user), user_id=44)
        await store_failed_simulations(factory, _ago(5, 4, 3, 2, 1))
        await store_failed_simulations(
            factory, _ago(*range(1, 21)), user_id=44, repository_id=REPO_B
        )

        if retry_after is None:
            assert await _create(factory, _ALICE).execute(_REQUEST) is not None
        else:
            with pytest.raises(RulesSimulationRateLimited) as caught:
                await _create(factory, _ALICE).execute(_REQUEST)
            assert caught.value.retry_after == retry_after

    run_scenario(portal_env, scenario)


def test_two_users_never_take_the_same_last_place_of_a_repository(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await add_bob(factory)
        await store_failed_simulations(factory, _ago(*range(11, 30)), user_id=44)
        hour_ago = _NOW - timedelta(hours=1)

        async with SqlAlchemyRulesSimulationUnitOfWork(factory, _ALICE) as alice:
            _, repository = await alice.simulations.created_since(REPO_A, hour_ago)
            await alice.simulations.create(SIMULATION, _REQUEST, created_at=_NOW)
            bob = asyncio.create_task(_create(factory, _BOB).execute(_REQUEST))
            async with SqlAlchemyRulesSimulationUnitOfWork(factory, _BOB) as elsewhere:
                await asyncio.wait_for(
                    elsewhere.simulations.created_since(REPO_B, hour_ago), timeout=5
                )
            waiting = not (await asyncio.wait({bob}, timeout=0.5))[0]
            await alice.commit()

        with pytest.raises(RulesSimulationRateLimited):
            await bob
        assert repository.count == 19
        assert waiting, "a create must wait for the one before it in the repository"
        assert await _count(factory) == 20

    run_scenario(portal_env, scenario)
