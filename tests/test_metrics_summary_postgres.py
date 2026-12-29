"""Metrics summary aggregates visible runs by the UTC day they were created."""

from __future__ import annotations

import asyncio
import selectors
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID, uuid4

import pytest
from sqlalchemy import Connection, event, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.modules.auth.application.scope import AuthScope
from app.modules.auth.infrastructure.current_user import SqlAlchemyCurrentUserRepository
from app.modules.reviews.application.get_metrics_summary import GetMetricsSummary
from app.modules.reviews.application.list_pulls import ListRepositoryPulls
from app.modules.reviews.infrastructure.metrics_summary import SqlAlchemyMetricsSummary
from app.modules.reviews.infrastructure.pull_request_queries import SqlAlchemyPullRequestQueries
from tests.portal_postgres import (
    HEAD,
    INSTALL_A,
    PR_B,
    PR_CLOSED,
    PR_NEW,
    PR_OPEN,
    REPO_A,
    WS_A,
    WS_B,
    Env,
    clean_review_result,
    copy_seeded_run,
)

pytest_plugins = ("tests.portal_postgres",)
pytestmark = pytest.mark.integration

_NOW = datetime(2026, 10, 28, 12, tzinfo=UTC)
_RUN_OK = UUID("00000000-0000-4000-8000-000000003201")
_RUN_BAD = UUID("00000000-0000-4000-8000-000000003202")
_RUN_HIDDEN = UUID("00000000-0000-4000-8000-000000003203")
_FINDING = UUID("00000000-0000-4000-8000-000000003204")


def test_metrics_summary_counts_visible_runs_and_todays_spend(portal_env: Env) -> None:
    async def exercise() -> None:
        engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        scope = AuthScope(42, (WS_A,))
        try:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE workspaces SET name = 'alpha', daily_budget_usd = 1 WHERE id = :id"
                    ),
                    {"id": WS_A},
                )
                await session.execute(
                    text("UPDATE workspaces SET name = 'beta' WHERE id = :id"),
                    {"id": WS_B},
                )
                await session.execute(
                    text(
                        "UPDATE runs SET created_at = '2020-01-01T00:00:00Z', "
                        "finished_at = '2020-01-01T00:00:00Z'"
                    )
                )
                await copy_seeded_run(
                    session,
                    _RUN_OK,
                    PR_OPEN,
                    "succeeded",
                    datetime(2026, 10, 26, 10, tzinfo=UTC),
                    datetime(2026, 10, 26, 11, tzinfo=UTC),
                    "a" * 64,
                )
                await copy_seeded_run(
                    session,
                    _RUN_BAD,
                    PR_NEW,
                    "failed",
                    datetime(2026, 10, 28, 8, tzinfo=UTC),
                    datetime(2026, 10, 28, 8, 30, tzinfo=UTC),
                    "b" * 64,
                )
                await copy_seeded_run(
                    session,
                    _RUN_HIDDEN,
                    PR_B,
                    "succeeded",
                    datetime(2026, 10, 27, 10, tzinfo=UTC),
                    datetime(2026, 10, 27, 11, tzinfo=UTC),
                    "c" * 64,
                )
                await session.execute(
                    text(
                        "INSERT INTO findings (id, run_id, file_path, line_start, severity, "
                        "confidence, category, title, body, published, inline_comment) VALUES "
                        "(:id, :run, 'auth.py', 4, 'high', 0.90, 'security', 'Secret', "
                        "'A secret is logged', true, false)"
                    ),
                    {"id": _FINDING, "run": _RUN_OK},
                )
                await session.execute(
                    text(
                        "INSERT INTO usage_events (id, run_id, workspace_id, provider, model, "
                        "operation, tokens_in, tokens_out, cost_usd, created_at) VALUES "
                        "(:a, :ok, :ws_a, 'openai', 'gpt', 'review', 10, 4, 0.200, "
                        "'2026-10-26T10:00:00Z'), "
                        "(:b, :ok, :ws_a, 'openai', 'gpt', 'review', 5, 1, 0.050, "
                        "'2026-10-28T01:00:00Z'), "
                        "(:c, :bad, :ws_a, 'openai', 'gpt', 'review', 1, 2, 0.125, "
                        "'2026-10-28T08:00:00Z'), "
                        "(:d, :hidden, :ws_b, 'openai', 'gpt', 'review', 1000, 1, 9, "
                        "'2026-10-28T02:00:00Z')"
                    ),
                    {
                        "a": UUID("00000000-0000-4000-8000-000000003211"),
                        "b": UUID("00000000-0000-4000-8000-000000003212"),
                        "c": UUID("00000000-0000-4000-8000-000000003213"),
                        "d": UUID("00000000-0000-4000-8000-000000003214"),
                        "ok": _RUN_OK,
                        "bad": _RUN_BAD,
                        "hidden": _RUN_HIDDEN,
                        "ws_a": WS_A,
                        "ws_b": WS_B,
                    },
                )
            statements: list[str] = []

            def count(
                conn: object,
                cursor: object,
                statement: str,
                parameters: object,
                context: object,
                executemany: bool,
            ) -> None:
                del conn, cursor, parameters, context, executemany
                if statement.lstrip().lower().startswith("select"):
                    statements.append(statement)

            event.listen(engine.sync_engine, "before_cursor_execute", count)
            try:
                summary = await GetMetricsSummary(
                    SqlAlchemyMetricsSummary(factory, scope), now=lambda: _NOW
                ).execute(scope, range="7d", repo=None)
                first_selects = len(statements)
                async with factory.begin() as session:
                    await copy_seeded_run(
                        session,
                        UUID("00000000-0000-4000-8000-000000003220"),
                        PR_CLOSED,
                        "succeeded",
                        datetime(2026, 10, 27, 9, tzinfo=UTC),
                        datetime(2026, 10, 27, 10, tzinfo=UTC),
                        "e" * 64,
                    )
                statements.clear()
                await GetMetricsSummary(
                    SqlAlchemyMetricsSummary(factory, scope), now=lambda: _NOW
                ).execute(scope, range="7d", repo=None)
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", count)
        finally:
            await engine.dispose()

        # Runs by day and state, terminal heads, their saved results, the diff fallback of a
        # head without one, findings by day, severity and category, workspaces.
        assert first_selects == 6
        assert len(statements) == first_selects
        assert summary.totals.runs_by_status.succeeded == 1
        assert summary.totals.runs_by_status.failed == 1
        assert summary.totals.runs_by_status.queued == 0
        assert summary.totals.pulls_by_verdict.blocking == 1
        assert summary.totals.pulls_by_verdict.no_verdict == 1
        assert summary.totals.findings_by_severity.high == 1
        assert summary.totals.findings_by_severity.critical == 0
        assert summary.totals.findings_by_category.security == 1
        assert summary.totals.findings_by_category.correctness == 0
        assert summary.totals.tokens_in == 16
        assert summary.totals.tokens_out == 7
        assert summary.totals.cost_usd == Decimal("0.375")
        assert summary.totals.succeeded_average_duration_seconds == 3600.0
        by_day = {item.day.isoformat(): item for item in summary.series}
        assert by_day["2026-10-26"].run_count == 1
        assert by_day["2026-10-26"].cost_usd == Decimal("0.250")
        assert by_day["2026-10-26"].average_duration_seconds == 3600.0
        assert by_day["2026-10-26"].findings_by_category.security == 1
        assert by_day["2026-10-27"].run_count == 0
        assert by_day["2026-10-27"].cost_usd == Decimal("0")
        assert by_day["2026-10-27"].findings_by_category.security == 0
        assert by_day["2026-10-28"].run_count == 1
        assert by_day["2026-10-28"].cost_usd == Decimal("0.125")
        assert by_day["2026-10-28"].average_duration_seconds == 0.0
        assert [item.name for item in summary.workspaces] == ["alpha"]
        assert summary.workspaces[0].spent_today_usd == Decimal("0.175")
        assert summary.workspaces[0].daily_budget_usd == Decimal("1")
        assert summary.workspaces[0].paused is False

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_metrics_summary_workspace_id_matches_auth_me(portal_env: Env) -> None:
    async def exercise() -> None:
        engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        scope = AuthScope(42, (WS_A, WS_B))
        try:
            current = await SqlAlchemyCurrentUserRepository(factory).get_current_user(scope)
            summary = await GetMetricsSummary(
                SqlAlchemyMetricsSummary(factory, scope), now=lambda: _NOW
            ).execute(scope, range="7d", repo=None)
        finally:
            await engine.dispose()

        assert current is not None
        me_ids = {item.id: item.name for item in current.workspaces}
        summary_ids = {item.id: item.name for item in summary.workspaces}
        assert summary_ids == me_ids
        assert set(summary_ids) == {WS_A, WS_B}

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_a_day_sums_runs_of_every_state_with_and_without_usage(portal_env: Env) -> None:
    async def exercise() -> None:
        engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        scope = AuthScope(42, (WS_A,))
        succeeded_with_usage = uuid4()
        cancelled_with_usage = uuid4()
        try:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE runs SET created_at = '2020-01-01T00:00:00Z', "
                        "finished_at = '2020-01-01T00:00:00Z'"
                    )
                )
                for run_id, pr, state, created, finished, key in (
                    (succeeded_with_usage, PR_OPEN, "succeeded", (27, 9, 0), (27, 9, 30), "f"),
                    (uuid4(), PR_NEW, "succeeded", (27, 10, 0), (27, 11, 0), "g"),
                    (cancelled_with_usage, PR_CLOSED, "cancelled", (27, 11, 0), (27, 11, 5), "h"),
                    (uuid4(), PR_OPEN, "failed", (28, 8, 0), (28, 8, 10), "i"),
                ):
                    await copy_seeded_run(
                        session,
                        run_id,
                        pr,
                        state,
                        datetime(2026, 10, created[0], created[1], created[2], tzinfo=UTC),
                        datetime(2026, 10, finished[0], finished[1], finished[2], tzinfo=UTC),
                        key * 64,
                    )
                await session.execute(
                    text(
                        "INSERT INTO usage_events (id, run_id, workspace_id, provider, model, "
                        "operation, tokens_in, tokens_out, cost_usd, created_at) VALUES "
                        "(gen_random_uuid(), :ok, :ws, 'openai', 'gpt', 'review', 3, 1, 0.100, "
                        "'2026-10-27T09:10:00Z'), "
                        "(gen_random_uuid(), :ok, :ws, 'openai', 'gpt', 'review', 2, 2, 0.025, "
                        "'2026-10-27T09:20:00Z'), "
                        "(gen_random_uuid(), :cancelled, :ws, 'openai', 'gpt', 'review', 7, 0, "
                        "0.500, '2026-10-27T11:01:00Z')"
                    ),
                    {"ok": succeeded_with_usage, "cancelled": cancelled_with_usage, "ws": WS_A},
                )
            summary = await GetMetricsSummary(
                SqlAlchemyMetricsSummary(factory, scope), now=lambda: _NOW
            ).execute(scope, range="7d", repo=None)
        finally:
            await engine.dispose()

        statuses = summary.totals.runs_by_status
        assert (statuses.succeeded, statuses.cancelled, statuses.failed) == (2, 1, 1)
        assert (statuses.queued, statuses.running, statuses.skipped) == (0, 0, 0)
        assert (summary.totals.tokens_in, summary.totals.tokens_out) == (12, 3)
        assert summary.totals.cost_usd == Decimal("0.625")
        # 30 and 60 minutes; cancelled and failed runs do not count.
        assert summary.totals.succeeded_average_duration_seconds == 2700.0
        by_day = {item.day.isoformat(): item for item in summary.series}
        assert by_day["2026-10-26"].run_count == 0
        assert (by_day["2026-10-27"].run_count, by_day["2026-10-27"].cost_usd) == (
            3,
            Decimal("0.625"),
        )
        assert by_day["2026-10-27"].average_duration_seconds == 2700.0
        assert (by_day["2026-10-28"].run_count, by_day["2026-10-28"].cost_usd) == (1, Decimal(0))
        assert by_day["2026-10-28"].average_duration_seconds == 0.0

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_a_day_counts_each_category_across_severities(portal_env: Env) -> None:
    async def exercise() -> None:
        engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        scope = AuthScope(42, (WS_A,))
        first, second = uuid4(), uuid4()
        try:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE runs SET created_at = '2020-01-01T00:00:00Z', "
                        "finished_at = '2020-01-01T00:00:00Z'"
                    )
                )
                await copy_seeded_run(
                    session,
                    first,
                    PR_OPEN,
                    "succeeded",
                    datetime(2026, 10, 26, 10, tzinfo=UTC),
                    datetime(2026, 10, 26, 11, tzinfo=UTC),
                    "j" * 64,
                )
                await copy_seeded_run(
                    session,
                    second,
                    PR_NEW,
                    "succeeded",
                    datetime(2026, 10, 27, 10, tzinfo=UTC),
                    datetime(2026, 10, 27, 11, tzinfo=UTC),
                    "k" * 64,
                )
                await _finding(session, first, "critical", "security", published=True)
                await _finding(session, first, "high", "security", published=True)
                await _finding(session, first, "low", "readability", published=True)
                await _finding(session, second, "high", "security", published=True)
                await _finding(session, second, "medium", "performance", published=True)
                await _finding(session, second, "info", "correctness", published=False)
            summary = await GetMetricsSummary(
                SqlAlchemyMetricsSummary(factory, scope), now=lambda: _NOW
            ).execute(scope, range="7d", repo=None)
        finally:
            await engine.dispose()

        severity = summary.totals.findings_by_severity
        assert (severity.critical, severity.high, severity.medium, severity.low, severity.info) == (
            1,
            2,
            1,
            1,
            0,
        )
        category = summary.totals.findings_by_category
        assert (
            category.security,
            category.correctness,
            category.performance,
            category.readability,
        ) == (3, 0, 1, 1)
        by_day = {item.day.isoformat(): item.findings_by_category for item in summary.series}
        assert (by_day["2026-10-26"].security, by_day["2026-10-26"].readability) == (2, 1)
        assert by_day["2026-10-26"].performance == 0
        assert (by_day["2026-10-27"].security, by_day["2026-10-27"].performance) == (1, 1)
        assert by_day["2026-10-27"].correctness == 0

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_a_summary_only_head_has_no_verdict_and_its_result_is_not_read(portal_env: Env) -> None:
    async def exercise() -> None:
        engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        scope = AuthScope(42, (WS_A,))
        clean, stopped = uuid4(), uuid4()
        try:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE runs SET created_at = '2020-01-01T00:00:00Z', "
                        "finished_at = '2020-01-01T00:00:00Z'"
                    )
                )
                for run_id, pr, key in ((clean, PR_OPEN, "l"), (stopped, PR_NEW, "m")):
                    await copy_seeded_run(
                        session,
                        run_id,
                        pr,
                        "succeeded",
                        datetime(2026, 10, 26, 10, tzinfo=UTC),
                        datetime(2026, 10, 26, 11, tzinfo=UTC),
                        key * 64,
                    )
                await session.execute(
                    text(
                        "INSERT INTO run_actions (id, run_id, index, tool, request, response, "
                        "started_at, duration_ms) VALUES (:id, :run, 0, 'review.postprocess', "
                        "'{}'::jsonb, CAST(:body AS jsonb), :at, 1)"
                    ),
                    {
                        "id": uuid4(),
                        "run": clean,
                        "body": clean_review_result(HEAD),
                        "at": datetime(2026, 10, 26, 11, tzinfo=UTC),
                    },
                )
                # The stage stopped before the model: no saved result, no diff rows.
                await session.execute(
                    text(
                        "INSERT INTO context_payloads (id, run_id, schema_version, summary) "
                        "VALUES (:id, :run, 1, "
                        '\'{"status": "summary_only", "summary_only_stop": true}\')'
                    ),
                    {"id": uuid4(), "run": stopped},
                )
            statements: list[str] = []

            def record(
                conn: object,
                cursor: object,
                statement: str,
                parameters: object,
                context: object,
                executemany: bool,
            ) -> None:
                del conn, cursor, parameters, context, executemany
                if statement.lstrip().lower().startswith("select"):
                    statements.append(statement)

            event.listen(engine.sync_engine, "before_cursor_execute", record)
            try:
                summary = await GetMetricsSummary(
                    SqlAlchemyMetricsSummary(factory, scope), now=lambda: _NOW
                ).execute(scope, range="7d", repo=None)
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", record)
            page = await ListRepositoryPulls(SqlAlchemyPullRequestQueries(factory, scope)).execute(
                REPO_A, state="all", limit=20
            )
        finally:
            await engine.dispose()

        buckets = summary.totals.pulls_by_verdict
        assert (buckets.clean, buckets.no_verdict, buckets.attention, buckets.blocking) == (
            1,
            1,
            0,
            0,
        )
        # The pull list derives the same verdicts on its own path.
        assert page is not None
        verdicts = {
            item.number: None if item.latest_run is None else item.latest_run.verdict
            for item in page.items
        }
        # PR_OPEN is #1, PR_NEW is #3 (tests.portal_postgres).
        assert (verdicts[1], verdicts[3]) == ("clean", None)
        # Runs, heads, the one saved result, findings, workspaces: the summary-only head
        # needs no saved result, so the diff fallback for a missing one is never read.
        assert len(statements) == 5

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_the_summary_reads_without_jit_and_leaves_the_pooled_connection_as_it_was(
    portal_env: Env,
) -> None:
    async def exercise() -> tuple[list[str], object, object]:
        # One pooled connection, as in the API, so a leaked setting would show on it.
        engine = create_async_engine(
            portal_env.database_url,
            connect_args={"options": f"-csearch_path={portal_env.schema}"},
            pool_size=1,
            max_overflow=0,
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        scope = AuthScope(42, (WS_A,))
        statements: list[str] = []

        def record(
            conn: object,
            cursor: object,
            statement: str,
            parameters: object,
            context: object,
            executemany: bool,
        ) -> None:
            del conn, cursor, parameters, context, executemany
            statements.append(" ".join(statement.split()))

        try:
            async with engine.connect() as connection:
                before = await connection.scalar(text("SHOW jit"))
            event.listen(engine.sync_engine, "before_cursor_execute", record)
            try:
                await GetMetricsSummary(
                    SqlAlchemyMetricsSummary(factory, scope), now=lambda: _NOW
                ).execute(scope, range="30d", repo=None)
            finally:
                event.remove(engine.sync_engine, "before_cursor_execute", record)
            async with engine.connect() as connection:
                after = await connection.scalar(text("SHOW jit"))
        finally:
            await engine.dispose()
        return statements, before, after

    statements, before, after = asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )

    # JIT compilation of the window aggregates cost more than it saved (docs/test-plan).
    assert statements[0] == "SET LOCAL jit = off"
    assert all(statement.upper().startswith("SELECT") for statement in statements[1:])
    assert after == before


def test_metrics_summary_matches_pull_verdicts_and_published_findings(
    portal_env: Env,
) -> None:
    async def exercise() -> None:
        engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        scope = AuthScope(42, (WS_A,))
        old = UUID("00000000-0000-4000-8000-000000003231")
        latest = UUID("00000000-0000-4000-8000-000000003232")
        failed = UUID("00000000-0000-4000-8000-000000003233")
        clean = UUID("00000000-0000-4000-8000-000000003234")
        try:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE runs SET created_at = '2020-01-01T00:00:00Z', "
                        "finished_at = '2020-01-01T00:00:00Z'"
                    )
                )
                await copy_seeded_run(
                    session,
                    old,
                    PR_OPEN,
                    "succeeded",
                    datetime(2026, 10, 26, 9, tzinfo=UTC),
                    datetime(2026, 10, 26, 10, tzinfo=UTC),
                    "f" * 64,
                )
                await copy_seeded_run(
                    session,
                    latest,
                    PR_OPEN,
                    "succeeded",
                    datetime(2026, 10, 26, 11, tzinfo=UTC),
                    datetime(2026, 10, 26, 12, tzinfo=UTC),
                    "g" * 64,
                )
                await copy_seeded_run(
                    session,
                    failed,
                    PR_CLOSED,
                    "failed",
                    datetime(2026, 10, 26, 11, tzinfo=UTC),
                    datetime(2026, 10, 26, 12, tzinfo=UTC),
                    "h" * 64,
                )
                await copy_seeded_run(
                    session,
                    clean,
                    PR_NEW,
                    "succeeded",
                    datetime(2026, 10, 26, 11, tzinfo=UTC),
                    datetime(2026, 10, 26, 12, tzinfo=UTC),
                    "i" * 64,
                )
                await _finding(session, old, "critical", "security", published=True)
                await _finding(session, latest, "medium", "correctness", published=True)
                await _finding(session, latest, "critical", "security", published=False)
                await _finding(
                    session, latest, "critical", "security", published=True, drop_reason="duplicate"
                )
                await session.execute(
                    text(
                        "INSERT INTO run_actions (id, run_id, index, tool, request, response, "
                        "started_at, duration_ms) VALUES (:id, :run, 0, 'review.postprocess', "
                        "'{}'::jsonb, CAST(:body AS jsonb), :at, 1)"
                    ),
                    {
                        "id": uuid4(),
                        "run": clean,
                        "body": clean_review_result(HEAD),
                        "at": datetime(2026, 10, 26, 12, tzinfo=UTC),
                    },
                )
            summary = await GetMetricsSummary(
                SqlAlchemyMetricsSummary(factory, scope), now=lambda: _NOW
            ).execute(scope, range="7d", repo=None)
            page = await ListRepositoryPulls(SqlAlchemyPullRequestQueries(factory, scope)).execute(
                REPO_A, state="all", limit=20
            )
        finally:
            await engine.dispose()

        assert page is not None
        verdicts = {
            item.number: None if item.latest_run is None else item.latest_run.verdict
            for item in page.items
        }
        assert verdicts == {1: "attention", 2: None, 3: "clean"}
        buckets = summary.totals.pulls_by_verdict
        assert buckets.attention == 1
        assert buckets.clean == 1
        assert buckets.blocking == 0
        assert buckets.no_verdict == 1
        assert summary.totals.findings_by_severity.critical == 1
        assert summary.totals.findings_by_severity.medium == 1
        assert summary.totals.findings_by_category.security == 1
        assert summary.totals.findings_by_category.correctness == 1
        day = next(item for item in summary.series if item.day.isoformat() == "2026-10-26")
        assert day.findings_by_category.security == 1
        assert day.findings_by_category.correctness == 1

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_metrics_summary_filters_repo_and_pauses_on_the_worker_rule(portal_env: Env) -> None:
    async def exercise() -> None:
        engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        scope = AuthScope(42, (WS_A,))
        extra_repo = UUID("00000000-0000-4000-8000-000000003241")
        extra_pr = UUID("00000000-0000-4000-8000-000000003242")
        own = UUID("00000000-0000-4000-8000-000000003243")
        extra_run = UUID("00000000-0000-4000-8000-000000003244")
        try:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE workspaces SET name = 'alpha', daily_budget_usd = 1 WHERE id = :id"
                    ),
                    {"id": WS_A},
                )
                await session.execute(
                    text(
                        "UPDATE runs SET created_at = '2020-01-01T00:00:00Z', "
                        "finished_at = '2020-01-01T00:00:00Z'"
                    )
                )
                await session.execute(
                    text(
                        "INSERT INTO repositories (id, provider_installation_id, external_id, "
                        "full_name, default_branch, web_url) VALUES (:id, :installation, 201, "
                        "'octo/extra', 'main', 'https://github.test/octo/extra')"
                    ),
                    {"id": extra_repo, "installation": INSTALL_A},
                )
                await session.execute(
                    text(
                        "INSERT INTO github_user_repository_access (github_user_id, "
                        "provider_installation_id, repository_external_id) "
                        "VALUES (42, :installation, 201)"
                    ),
                    {"installation": INSTALL_A},
                )
                await session.execute(
                    text(
                        "INSERT INTO code_changes (id, repository_id, external_id, "
                        "external_number, title, author_login, source_branch, target_branch, "
                        "base_sha, head_sha, state, web_url, provider_updated_at) "
                        "VALUES (:id, :repo, 950, 9, 'PR', 'octocat', 'feature', 'main', "
                        ":base, :head, 'open', 'https://github.test/pull/9', :updated)"
                    ),
                    {
                        "id": extra_pr,
                        "repo": extra_repo,
                        "base": "b" * 40,
                        "head": HEAD,
                        "updated": datetime(2026, 10, 26, tzinfo=UTC),
                    },
                )
                await copy_seeded_run(
                    session,
                    own,
                    PR_OPEN,
                    "succeeded",
                    datetime(2026, 10, 26, 10, tzinfo=UTC),
                    datetime(2026, 10, 26, 11, tzinfo=UTC),
                    "j" * 64,
                )
                await copy_seeded_run(
                    session,
                    extra_run,
                    extra_pr,
                    "succeeded",
                    datetime(2026, 10, 26, 10, tzinfo=UTC),
                    datetime(2026, 10, 26, 11, tzinfo=UTC),
                    "k" * 64,
                )
                await _finding(session, own, "medium", "correctness", published=True)
                await _finding(session, extra_run, "critical", "security", published=True)
                await session.execute(
                    text(
                        "INSERT INTO usage_events (id, run_id, workspace_id, provider, model, "
                        "operation, tokens_in, tokens_out, cost_usd, created_at) VALUES "
                        "(:own_id, :own, :ws, 'openai', 'gpt', 'review', 10, 1, 0.100, "
                        "'2026-10-26T10:00:00Z'), "
                        "(:extra_id, :extra, :ws, 'openai', 'gpt', 'review', 1000, 1, 0.510, "
                        "'2026-10-28T01:00:00Z')"
                    ),
                    {
                        "own_id": uuid4(),
                        "extra_id": uuid4(),
                        "own": own,
                        "extra": extra_run,
                        "ws": WS_A,
                    },
                )
            use_case = GetMetricsSummary(SqlAlchemyMetricsSummary(factory, scope), now=lambda: _NOW)
            visible = await use_case.execute(scope, range="7d", repo="octo/a")
            everything = await use_case.execute(scope, range="7d", repo=None)
            foreign = await use_case.execute(scope, range="7d", repo="octo/b")
            missing = await use_case.execute(scope, range="7d", repo="no/such")
            async with factory.begin() as session:
                await session.execute(
                    text("UPDATE workspaces SET daily_budget_usd = 0 WHERE id = :id"),
                    {"id": WS_A},
                )
            unlimited = await use_case.execute(scope, range="7d", repo=None)
        finally:
            await engine.dispose()

        assert visible.totals.tokens_in == 10
        assert everything.totals.tokens_in == 1010
        assert visible.totals.pulls_by_verdict.attention == 1
        assert visible.totals.pulls_by_verdict.blocking == 0
        assert visible.totals.findings_by_severity.medium == 1
        assert visible.totals.findings_by_severity.critical == 0
        assert visible.totals.findings_by_category.correctness == 1
        assert visible.totals.findings_by_category.security == 0
        assert everything.totals.pulls_by_verdict.attention == 1
        assert everything.totals.pulls_by_verdict.blocking == 1
        assert everything.totals.findings_by_severity.critical == 1
        assert everything.totals.findings_by_category.security == 1
        assert [item.name for item in visible.workspaces] == ["alpha"]
        assert visible.workspaces[0].paused is True
        assert visible.workspaces[0].spent_today_usd == Decimal("0.510")
        for empty in (foreign, missing):
            assert empty.totals.tokens_in == 0
            assert empty.totals.runs_by_status.succeeded == 0
            assert empty.totals.pulls_by_verdict.attention == 0
            assert empty.totals.pulls_by_verdict.blocking == 0
            assert empty.totals.findings_by_severity.medium == 0
            assert empty.totals.findings_by_severity.critical == 0
            assert empty.totals.findings_by_category.correctness == 0
            assert empty.totals.findings_by_category.security == 0
            assert all(day.run_count == 0 for day in empty.series)
            assert [item.name for item in empty.workspaces] == ["alpha"]
        assert unlimited.workspaces[0].paused is False
        assert unlimited.workspaces[0].daily_budget_usd == Decimal(0)

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_metrics_summary_buckets_utc_days_under_non_utc_session_timezone(
    portal_env: Env,
) -> None:
    # 2026-10-27T23:30:00Z is 2026-10-28T08:30:00+09 in Asia/Tokyo, so a session-local
    # timezone would misbucket the late-UTC run/spend into 2026-10-28 unless SQL uses UTC.
    async def exercise() -> None:
        engine = portal_env.engine()

        @event.listens_for(engine.sync_engine, "begin")
        def set_tokyo_timezone(conn: Connection) -> None:
            conn.execute(text("SET TIME ZONE 'Asia/Tokyo'"))

        factory = async_sessionmaker(engine, expire_on_commit=False)
        scope = AuthScope(42, (WS_A,))
        late_utc_run = UUID("00000000-0000-4000-8000-000000003301")
        early_utc_run = UUID("00000000-0000-4000-8000-000000003302")
        try:
            async with factory.begin() as session:
                assert await session.scalar(text("SHOW TIME ZONE")) == "Asia/Tokyo"
                await session.execute(
                    text(
                        "UPDATE workspaces SET name = 'alpha', daily_budget_usd = 1 WHERE id = :id"
                    ),
                    {"id": WS_A},
                )
                await session.execute(
                    text(
                        "UPDATE runs SET created_at = '2020-01-01T00:00:00Z', "
                        "finished_at = '2020-01-01T00:00:00Z'"
                    )
                )
                await copy_seeded_run(
                    session,
                    late_utc_run,
                    PR_OPEN,
                    "succeeded",
                    datetime(2026, 10, 27, 23, 30, tzinfo=UTC),
                    datetime(2026, 10, 27, 23, 35, tzinfo=UTC),
                    f"utc-late-{uuid4().hex}",
                )
                await copy_seeded_run(
                    session,
                    early_utc_run,
                    PR_NEW,
                    "succeeded",
                    datetime(2026, 10, 28, 0, 30, tzinfo=UTC),
                    datetime(2026, 10, 28, 0, 40, tzinfo=UTC),
                    f"utc-early-{uuid4().hex}",
                )
                await session.execute(
                    text(
                        "INSERT INTO usage_events (id, run_id, workspace_id, provider, model, "
                        "operation, tokens_in, tokens_out, cost_usd, created_at) VALUES "
                        "(:a, :late, :ws, 'openai', 'gpt', 'review', 10, 1, 0.250, "
                        "'2026-10-27T23:59:59Z'), "
                        "(:b, :early, :ws, 'openai', 'gpt', 'review', 20, 2, 0.200, "
                        "'2026-10-28T00:00:00Z')"
                    ),
                    {
                        "a": uuid4(),
                        "b": uuid4(),
                        "late": late_utc_run,
                        "early": early_utc_run,
                        "ws": WS_A,
                    },
                )

            use_case = GetMetricsSummary(SqlAlchemyMetricsSummary(factory, scope), now=lambda: _NOW)
            summary = await use_case.execute(scope, range="7d", repo=None)
            by_day = {day.day.isoformat(): day for day in summary.series}
            assert by_day["2026-10-27"].run_count == 1
            assert by_day["2026-10-27"].cost_usd == Decimal("0.250")
            assert by_day["2026-10-28"].run_count == 1
            assert by_day["2026-10-28"].cost_usd == Decimal("0.200")
            assert summary.workspaces[0].spent_today_usd == Decimal("0.200")
        finally:
            event.remove(engine.sync_engine, "begin", set_tokyo_timezone)
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_metrics_summary_pause_boundary_at_exact_half_dollar(portal_env: Env) -> None:
    async def exercise() -> None:
        engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        scope = AuthScope(42, (WS_A,))
        run_id = UUID("00000000-0000-4000-8000-000000003305")
        try:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE workspaces SET name = 'alpha', daily_budget_usd = 1 WHERE id = :id"
                    ),
                    {"id": WS_A},
                )
                await copy_seeded_run(
                    session,
                    run_id,
                    PR_OPEN,
                    "succeeded",
                    datetime(2026, 10, 28, 0, 30, tzinfo=UTC),
                    datetime(2026, 10, 28, 0, 40, tzinfo=UTC),
                    f"half-dollar-{uuid4().hex}",
                )
                await session.execute(
                    text(
                        "INSERT INTO usage_events (id, run_id, workspace_id, provider, model, "
                        "operation, tokens_in, tokens_out, cost_usd, created_at) VALUES "
                        "(:a, :run, :ws, 'openai', 'gpt', 'review', 20, 2, 0.500000, "
                        "'2026-10-28T00:00:00Z')"
                    ),
                    {"a": uuid4(), "run": run_id, "ws": WS_A},
                )

            use_case = GetMetricsSummary(SqlAlchemyMetricsSummary(factory, scope), now=lambda: _NOW)
            at_exact = await use_case.execute(scope, range="7d", repo=None)
            assert at_exact.workspaces[0].spent_today_usd == Decimal("0.500000")
            assert at_exact.workspaces[0].paused is False

            async with factory.begin() as session:
                await session.execute(
                    text(
                        "INSERT INTO usage_events (id, run_id, workspace_id, provider, model, "
                        "operation, tokens_in, tokens_out, cost_usd, created_at) VALUES "
                        "(:b, :run, :ws, 'openai', 'gpt', 'review', 1, 1, 0.000001, "
                        "'2026-10-28T00:01:00Z')"
                    ),
                    {"b": uuid4(), "run": run_id, "ws": WS_A},
                )
            tripped = await use_case.execute(scope, range="7d", repo=None)
            assert tripped.workspaces[0].spent_today_usd == Decimal("0.500001")
            assert tripped.workspaces[0].paused is True
        finally:
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_metrics_summary_lists_only_granted_active_workspaces_regardless_of_repo(
    portal_env: Env,
) -> None:
    async def exercise() -> None:
        engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        ws_deleted = UUID("00000000-0000-4000-8000-000000003310")
        ungranted = UUID("00000000-0000-4000-8000-000000003311")
        try:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE workspaces SET name = 'alpha', daily_budget_usd = 2 WHERE id = :id"
                    ),
                    {"id": WS_A},
                )
                await session.execute(
                    text(
                        "UPDATE workspaces SET name = 'beta', daily_budget_usd = 3 WHERE id = :id"
                    ),
                    {"id": WS_B},
                )
                await session.execute(
                    text(
                        "INSERT INTO workspaces (id, name, daily_budget_usd, status) VALUES "
                        "(:del, 'gamma', 5, 'deleted'), "
                        "(:ung, 'delta', 5, 'active')"
                    ),
                    {"del": ws_deleted, "ung": ungranted},
                )
                await session.execute(
                    text(
                        "INSERT INTO github_user_workspace_access "
                        "(github_user_id, workspace_id) VALUES (42, :b), (42, :del), (43, :ung) "
                        "ON CONFLICT DO NOTHING"
                    ),
                    {"b": WS_B, "del": ws_deleted, "ung": ungranted},
                )

            scope = AuthScope(42, (WS_A, WS_B, ws_deleted, ungranted))
            use_case = GetMetricsSummary(SqlAlchemyMetricsSummary(factory, scope), now=lambda: _NOW)
            filtered = await use_case.execute(scope, range="7d", repo="octo/a")
            assert [item.name for item in filtered.workspaces] == ["alpha", "beta"]
        finally:
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_metrics_summary_terminal_ordering_tie_breaks_by_id_and_ignores_in_flight(
    portal_env: Env,
) -> None:
    async def exercise() -> None:
        engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        tie_time = datetime(2026, 10, 27, 15, tzinfo=UTC)
        tie_low = UUID("00000000-0000-4000-8000-000000003321")
        tie_high = UUID("00000000-0000-4000-8000-000000003322")
        no_finish = UUID("00000000-0000-4000-8000-000000003323")
        in_flight = UUID("00000000-0000-4000-8000-000000003324")
        try:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE runs SET created_at = '2020-01-01T00:00:00Z', "
                        "finished_at = '2020-01-01T00:00:00Z'"
                    )
                )
                # Same finished_at tie on PR_OPEN: tie_high (id > tie_low) has clean result;
                # newer in_flight running attempt and null-finished_at succeeded row must not win.
                await copy_seeded_run(
                    session,
                    tie_low,
                    PR_OPEN,
                    "succeeded",
                    datetime(2026, 10, 27, 14, tzinfo=UTC),
                    tie_time,
                    f"tie-low-{uuid4().hex}",
                )
                await _finding(session, tie_low, "critical", "security", published=True)
                await copy_seeded_run(
                    session,
                    tie_high,
                    PR_OPEN,
                    "succeeded",
                    datetime(2026, 10, 27, 13, tzinfo=UTC),
                    tie_time,
                    f"tie-high-{uuid4().hex}",
                )
                await session.execute(
                    text(
                        "INSERT INTO run_actions (id, run_id, index, tool, request, response, "
                        "started_at, duration_ms) VALUES (:id, :run, 0, 'review.postprocess', "
                        "'{}'::jsonb, CAST(:body AS jsonb), :at, 1)"
                    ),
                    {
                        "id": uuid4(),
                        "run": tie_high,
                        "body": clean_review_result(HEAD),
                        "at": tie_time,
                    },
                )
                await copy_seeded_run(
                    session,
                    no_finish,
                    PR_OPEN,
                    "succeeded",
                    datetime(2026, 10, 27, 16, tzinfo=UTC),
                    tie_time,
                    f"no-finish-{uuid4().hex}",
                )
                await copy_seeded_run(
                    session,
                    in_flight,
                    PR_OPEN,
                    "running",
                    datetime(2026, 10, 27, 17, tzinfo=UTC),
                    tie_time,
                    f"in-flight-{uuid4().hex}",
                )
                await session.execute(
                    text("UPDATE runs SET finished_at = NULL WHERE id IN (:nf, :inf)"),
                    {"nf": no_finish, "inf": in_flight},
                )

            scope = AuthScope(42, (WS_A,))
            use_case = GetMetricsSummary(SqlAlchemyMetricsSummary(factory, scope), now=lambda: _NOW)
            filtered = await use_case.execute(scope, range="7d", repo="octo/a")
            assert filtered.totals.pulls_by_verdict.clean == 1
            assert filtered.totals.pulls_by_verdict.blocking == 0
            assert filtered.totals.pulls_by_verdict.no_verdict == 0
        finally:
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_metrics_summary_succeeded_without_finished_at_keeps_zero_duration(
    portal_env: Env,
) -> None:
    async def exercise() -> None:
        engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        no_finish = UUID("00000000-0000-4000-8000-000000003330")
        try:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE runs SET created_at = '2020-01-01T00:00:00Z', "
                        "finished_at = '2020-01-01T00:00:00Z'"
                    )
                )
                await copy_seeded_run(
                    session,
                    no_finish,
                    PR_OPEN,
                    "succeeded",
                    datetime(2026, 10, 27, 16, tzinfo=UTC),
                    datetime(2026, 10, 27, 16, 1, tzinfo=UTC),
                    f"no-finish-only-{uuid4().hex}",
                )
                await session.execute(
                    text("UPDATE runs SET finished_at = NULL WHERE id = :nf"),
                    {"nf": no_finish},
                )

            scope = AuthScope(42, (WS_A,))
            use_case = GetMetricsSummary(SqlAlchemyMetricsSummary(factory, scope), now=lambda: _NOW)
            summary = await use_case.execute(scope, range="7d", repo="octo/a")
            assert summary.totals.runs_by_status.succeeded == 1
            assert summary.totals.succeeded_average_duration_seconds == 0.0
        finally:
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


async def _finding(
    session: object,
    run_id: UUID,
    severity: str,
    category: str,
    *,
    published: bool,
    drop_reason: str | None = None,
) -> None:
    await session.execute(  # type: ignore[attr-defined]
        text(
            "INSERT INTO findings (id, run_id, file_path, line_start, severity, confidence, "
            "category, title, body, published, inline_comment, drop_reason) VALUES "
            "(:id, :run, 'auth.py', 4, :severity, 0.90, :category, 'Title', 'Body', "
            ":published, false, :drop_reason)"
        ),
        {
            "id": uuid4(),
            "run": run_id,
            "severity": severity,
            "category": category,
            "published": published,
            "drop_reason": drop_reason,
        },
    )
