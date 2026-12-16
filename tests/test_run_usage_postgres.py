"""Run list and detail budget share one sum of every usage event."""

from __future__ import annotations

import asyncio
import os
import selectors
from collections.abc import Iterator
from datetime import datetime, timedelta
from decimal import Decimal
from uuid import UUID

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.auth.application.scope import AuthScope
from app.modules.reviews.application.get_run import GetRunDetail
from app.modules.reviews.infrastructure.run_repository import SqlAlchemyRunRepository
from tests.portal_postgres import NOW, RUN_ATTEMPTED, RUN_DONE, WS_A, Env, portal_schema

pytestmark = pytest.mark.integration

_EVENT_EARLIER = UUID("00000000-0000-4000-8000-000000003101")
_EVENT_LATER = UUID("00000000-0000-4000-8000-000000003102")
_EVENT_FAILED = UUID("00000000-0000-4000-8000-000000003103")


@pytest.fixture
def usage_env() -> Iterator[Env]:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip("set TEST_DATABASE_URL to run PostgreSQL integration tests")
    with portal_schema(database_url, None) as env:
        yield env


async def _insert_usage_event(
    session: AsyncSession,
    *,
    event_id: UUID,
    run_id: UUID,
    tokens_in: int,
    tokens_out: int,
    cost_usd: Decimal,
    created_at: datetime,
) -> None:
    await session.execute(
        text(
            "INSERT INTO usage_events (id, run_id, workspace_id, provider, model, "
            "operation, tokens_in, tokens_out, cost_usd, created_at) VALUES "
            "(:event_id, :run_id, :workspace, 'openai', 'gpt', 'review', "
            ":tokens_in, :tokens_out, :cost_usd, :created_at)"
        ),
        {
            "event_id": event_id,
            "run_id": run_id,
            "workspace": WS_A,
            "tokens_in": tokens_in,
            "tokens_out": tokens_out,
            "cost_usd": cost_usd,
            "created_at": created_at,
        },
    )


def test_run_usage_sums_multiple_attempts_and_matches_detail_budget(usage_env: Env) -> None:
    async def exercise() -> None:
        engine = usage_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        repository = SqlAlchemyRunRepository(factory, scope=AuthScope(42, (WS_A,)))
        try:
            async with factory.begin() as session:
                await session.execute(
                    text("UPDATE runs SET attempt = 2 WHERE id = :id"),
                    {"id": RUN_DONE},
                )
                await _insert_usage_event(
                    session,
                    event_id=_EVENT_EARLIER,
                    run_id=RUN_DONE,
                    tokens_in=1,
                    tokens_out=2,
                    cost_usd=Decimal("0.125"),
                    created_at=NOW - timedelta(minutes=2),
                )
                await _insert_usage_event(
                    session,
                    event_id=_EVENT_LATER,
                    run_id=RUN_DONE,
                    tokens_in=2,
                    tokens_out=3,
                    cost_usd=Decimal("0.250"),
                    created_at=NOW - timedelta(minutes=1),
                )

            item = await repository.get_run(RUN_DONE)
            listed_page = await repository.list_runs(
                status=None, repository="octo/a", cursor=None, limit=10
            )
            listed = next(row for row in listed_page if row.id == RUN_DONE)
            detail = await GetRunDetail(repository).execute(RUN_DONE)

            assert item is not None
            assert (item.usage.tokens_in, item.usage.tokens_out, item.usage.cost_usd) == (
                3,
                5,
                Decimal("0.375"),
            )
            assert (listed.usage.tokens_in, listed.usage.tokens_out, listed.usage.cost_usd) == (
                3,
                5,
                Decimal("0.375"),
            )
            assert detail is not None and detail.budget is not None
            assert (
                detail.budget.tokens_in,
                detail.budget.tokens_out,
                detail.budget.cost_usd,
            ) == (3, 5, Decimal("0.375"))
        finally:
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_run_usage_returns_zeros_and_null_budget_without_events(usage_env: Env) -> None:
    async def exercise() -> None:
        engine = usage_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        repository = SqlAlchemyRunRepository(factory, scope=AuthScope(42, (WS_A,)))
        try:
            item = await repository.get_run(RUN_ATTEMPTED)
            listed_page = await repository.list_runs(
                status=None, repository="octo/a", cursor=None, limit=10
            )
            listed = next(row for row in listed_page if row.id == RUN_ATTEMPTED)
            detail = await GetRunDetail(repository).execute(RUN_ATTEMPTED)

            assert item is not None
            assert (item.usage.tokens_in, item.usage.tokens_out, item.usage.cost_usd) == (
                0,
                0,
                Decimal("0"),
            )
            assert (listed.usage.tokens_in, listed.usage.tokens_out, listed.usage.cost_usd) == (
                0,
                0,
                Decimal("0"),
            )
            assert detail is not None and detail.budget is None
        finally:
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_run_usage_includes_cost_recorded_on_failed_runs(usage_env: Env) -> None:
    async def exercise() -> None:
        engine = usage_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        repository = SqlAlchemyRunRepository(factory, scope=AuthScope(42, (WS_A,)))
        try:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE runs SET state = 'failed', error_code = 'llm_unavailable' "
                        "WHERE id = :id"
                    ),
                    {"id": RUN_ATTEMPTED},
                )
                await _insert_usage_event(
                    session,
                    event_id=_EVENT_FAILED,
                    run_id=RUN_ATTEMPTED,
                    tokens_in=400,
                    tokens_out=55,
                    cost_usd=Decimal("0.045"),
                    created_at=NOW - timedelta(minutes=1),
                )

            item = await repository.get_run(RUN_ATTEMPTED)
            listed_page = await repository.list_runs(
                status=None, repository="octo/a", cursor=None, limit=10
            )
            listed = next(row for row in listed_page if row.id == RUN_ATTEMPTED)
            detail = await GetRunDetail(repository).execute(RUN_ATTEMPTED)

            assert item is not None
            assert (item.usage.tokens_in, item.usage.tokens_out, item.usage.cost_usd) == (
                400,
                55,
                Decimal("0.045"),
            )
            assert (listed.usage.tokens_in, listed.usage.tokens_out, listed.usage.cost_usd) == (
                400,
                55,
                Decimal("0.045"),
            )
            assert detail is not None and detail.budget is not None
            assert (
                detail.budget.tokens_in,
                detail.budget.tokens_out,
                detail.budget.cost_usd,
            ) == (400, 55, Decimal("0.045"))
        finally:
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_run_usage_keeps_list_query_count_constant_across_page_sizes(usage_env: Env) -> None:
    async def exercise() -> None:
        engine = usage_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        repository = SqlAlchemyRunRepository(factory, scope=AuthScope(42, (WS_A,)))
        statements: list[str] = []

        def record(
            connection: object,
            cursor: object,
            statement: str,
            parameters: object,
            context: object,
            many: bool,
        ) -> None:
            del connection, cursor, parameters, context, many
            statements.append(statement)

        try:
            event.listen(engine.sync_engine, "before_cursor_execute", record)
            try:
                page_of_one = await repository.list_runs(
                    status=None, repository="octo/a", cursor=None, limit=1
                )
                one_run_statements = list(statements)
                statements.clear()
                page_of_three = await repository.list_runs(
                    status=None, repository="octo/a", cursor=None, limit=3
                )
                three_run_statements = list(statements)
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", record)

            assert len(page_of_one) == 1
            assert len(page_of_three) == 3
            assert _selects(one_run_statements) == 1
            assert _selects(three_run_statements) == 1
        finally:
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def _selects(statements: list[str]) -> int:
    return sum(1 for statement in statements if statement.lstrip().upper().startswith("SELECT"))
