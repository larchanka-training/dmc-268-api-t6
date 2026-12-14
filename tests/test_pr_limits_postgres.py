"""PostgreSQL integration tests for RunGuard T5 rate-limit windows and index (#314 Part 2)."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alembic import command
from app.modules.reviews.application.check_runs import (
    CheckRunTarget,
    CheckRunView,
    RunProviderCheckpoint,
)
from app.modules.reviews.application.handle_review_run import (
    ClaimedAttempt,
    DeliveryOutcome,
    HandleReviewRun,
)
from app.modules.reviews.application.pr_limits import (
    RATE_LIMIT_PR_1H_WINDOW,
    RATE_LIMIT_PR_5M_WINDOW,
    RATE_LIMIT_WORKSPACE_24H_WINDOW,
    RateLimitWindowCounts,
)
from app.modules.reviews.infrastructure.run_lifecycle_store import (
    SqlAlchemyRunLifecycleStore,
    SqlAlchemyRunLifecycleUnitOfWork,
)
from app.modules.reviews.infrastructure.run_repository import SqlAlchemyRunRepository
from tests.portal_postgres import (
    HEAD,
    INSTALL_A,
    PR_NEW,
    PR_OPEN,
    PROMPT,
    REPO_A,
    RULE_A,
    WS_A,
    WS_B,
    Env,
    portal_schema,
)
from tests.review_run_worker_fakes import RetryQueue
from tests.template_database import alembic_config, migrated_connection

_NOW = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
_REPO_A2 = UUID("00000000-0000-4000-8000-0000000000a9")
_PR_A2 = UUID("00000000-0000-4000-8000-0000000000aa")


@pytest.fixture
def rate_limit_env() -> Iterator[Env]:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip("set TEST_DATABASE_URL to run PostgreSQL integration tests")
    with portal_schema(database_url, None) as env:
        yield env


async def _insert_run(
    session: AsyncSession,
    *,
    code_change_id: UUID,
    state: str,
    trigger: str = "webhook",
    started_at: datetime | None,
    attempt: int = 1,
    head_sha: str | None = None,
    error_code: str | None = None,
) -> UUID:
    run_id = uuid4()
    sha = head_sha or uuid4().hex + "0" * 8
    await session.execute(
        text(
            """
            INSERT INTO runs (
                id, code_change_id, head_sha, base_sha, base_ref, idempotency_key,
                state, trigger, engine, rule_version_id, prompt_version_id,
                attempt, started_at, available_at, error_code, origin_provider_installation_id
            ) VALUES (
                :id, :cc, :head, :base, 'main', :idem,
                CAST(:state AS run_state), :trigger, 'fast', :rule, :prompt,
                :attempt, :started_at, :available_at, :error_code, :origin
            )
            """
        ),
        {
            "id": run_id,
            "cc": code_change_id,
            "head": sha,
            "base": "b" * 40,
            "idem": f"rate-test:{run_id}",
            "state": state,
            "trigger": trigger,
            "rule": RULE_A,
            "prompt": PROMPT,
            "attempt": attempt,
            "started_at": started_at,
            "available_at": _NOW - timedelta(minutes=1),
            "error_code": error_code,
            "origin": INSTALL_A,
        },
    )
    return run_id


async def _add_second_repo_in_ws_a(session: AsyncSession) -> None:
    await session.execute(
        text(
            """
            INSERT INTO repositories (
                id, provider_installation_id, external_id, full_name,
                default_branch, web_url, enabled
            ) VALUES (
                :id, :inst, 199, 'octo/repo-two',
                'main', 'https://github.test/octo/repo-two', true
            )
            """
        ),
        {"id": _REPO_A2, "inst": INSTALL_A},
    )
    await session.execute(
        text(
            """
            INSERT INTO code_changes (
                id, repository_id, external_id, external_number, title, author_login,
                source_branch, target_branch, base_sha, head_sha, state, web_url,
                provider_updated_at
            ) VALUES (
                :id, :repo, 999, 99, 'Second repo PR', 'alice',
                'feat', 'main', :base, :head, 'open', 'https://github.test/pull/99', :updated
            )
            """
        ),
        {"id": _PR_A2, "repo": _REPO_A2, "base": "b" * 40, "head": HEAD, "updated": _NOW},
    )


class _RecordingCheckRuns:
    def __init__(self) -> None:
        self.views: list[tuple[CheckRunTarget, CheckRunView]] = []

    async def upsert(
        self, target: CheckRunTarget, view: CheckRunView, *, checkpoint: RunProviderCheckpoint
    ) -> None:
        await checkpoint()
        self.views.append((target, view))


def _plan_uses_index(plan: Any, index_name: str) -> bool:
    if isinstance(plan, dict):
        if plan.get("Index Name") == index_name:
            return True
        return any(_plan_uses_index(value, index_name) for value in plan.values())
    if isinstance(plan, list):
        return any(_plan_uses_index(item, index_name) for item in plan)
    return False


@pytest.mark.integration
def test_rate_limit_sql_windows_count_started_at_and_filter_non_consuming_runs(
    rate_limit_env: Env,
) -> None:
    """INC §7.3.1: count by started_at across PR/repo/ws, include cancelled, skip non-consuming."""

    async def exercise() -> None:
        engine = rate_limit_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session:
                # Clear seeded runs from portal_schema so counts are exact.
                await session.execute(text("TRUNCATE runs CASCADE"))
                await _add_second_repo_in_ws_a(session)

                # Current queued run (started_at IS NULL, excluded both by id and started_at).
                current_run = await _insert_run(
                    session,
                    code_change_id=PR_OPEN,
                    state="queued",
                    trigger="webhook",
                    started_at=None,
                    attempt=0,
                    head_sha=HEAD,
                )

                # Counts in PR_OPEN: 1 succeeded @ -3m (webhook) + 1 cancelled @ -4m (manual)
                # + 1 failed @ -30m (webhook) + 1 succeeded @ -12h (webhook).
                await _insert_run(
                    session,
                    code_change_id=PR_OPEN,
                    state="succeeded",
                    trigger="webhook",
                    started_at=_NOW - timedelta(minutes=3),
                )
                await _insert_run(
                    session,
                    code_change_id=PR_OPEN,
                    state="cancelled",
                    trigger="manual",
                    started_at=_NOW - timedelta(minutes=4),
                    error_code="cancelled_by_user",
                )
                await _insert_run(
                    session,
                    code_change_id=PR_OPEN,
                    state="failed",
                    trigger="webhook",
                    started_at=_NOW - timedelta(minutes=30),
                    error_code="internal_error",
                )
                await _insert_run(
                    session,
                    code_change_id=PR_OPEN,
                    state="succeeded",
                    trigger="webhook",
                    started_at=_NOW - timedelta(hours=12),
                )

                # Older than 24h: MUST NOT count in any window.
                await _insert_run(
                    session,
                    code_change_id=PR_OPEN,
                    state="succeeded",
                    trigger="webhook",
                    started_at=_NOW - timedelta(hours=25),
                )

                # Non-consuming runs on PR_OPEN: skipped, unstarted queued, rerun, dry_run.
                await _insert_run(
                    session,
                    code_change_id=PR_OPEN,
                    state="skipped",
                    trigger="webhook",
                    started_at=_NOW - timedelta(minutes=1),
                    error_code="rate_limited",
                )
                await _insert_run(
                    session,
                    code_change_id=PR_OPEN,
                    state="succeeded",
                    trigger="rerun",
                    started_at=_NOW - timedelta(minutes=1),
                )
                await _insert_run(
                    session,
                    code_change_id=PR_OPEN,
                    state="succeeded",
                    trigger="dry_run",
                    started_at=_NOW - timedelta(minutes=1),
                )

                # Another PR in the same repo (REPO_A): 1 @ -20m, 1 @ -10h, 1 unstarted queued.
                await _insert_run(
                    session,
                    code_change_id=PR_NEW,
                    state="succeeded",
                    trigger="webhook",
                    started_at=_NOW - timedelta(minutes=20),
                )
                await _insert_run(
                    session,
                    code_change_id=PR_NEW,
                    state="succeeded",
                    trigger="webhook",
                    started_at=_NOW - timedelta(hours=10),
                )
                await _insert_run(
                    session,
                    code_change_id=PR_NEW,
                    state="queued",
                    trigger="webhook",
                    started_at=None,
                    attempt=0,
                )

                # Another repo in the same workspace (WS_A): 1 @ -15m, 1 @ -8h.
                await _insert_run(
                    session,
                    code_change_id=_PR_A2,
                    state="succeeded",
                    trigger="webhook",
                    started_at=_NOW - timedelta(minutes=15),
                )
                await _insert_run(
                    session,
                    code_change_id=_PR_A2,
                    state="succeeded",
                    trigger="webhook",
                    started_at=_NOW - timedelta(hours=8),
                )

                await session.commit()

                counts = await SqlAlchemyRunLifecycleStore(session).count_rate_limit_windows(
                    run_id=current_run,
                    workspace_id=WS_A,
                    repository_id=REPO_A,
                    code_change_id=PR_OPEN,
                    now=_NOW,
                )

            assert counts == RateLimitWindowCounts(
                pr_5m=2,
                pr_1h=3,
                repo_1h=4,
                repo_24h=6,
                ws_1h=5,
                ws_24h=8,
            )

            # Another workspace (WS_B) stays completely isolated.
            async with factory() as session:
                other_counts = await SqlAlchemyRunLifecycleStore(session).count_rate_limit_windows(
                    run_id=uuid4(),
                    workspace_id=WS_B,
                    repository_id=REPO_A,
                    code_change_id=PR_OPEN,
                    now=_NOW,
                )
            assert other_counts == RateLimitWindowCounts()
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_worker_skips_fourth_pr_burst_exposes_error_code_and_allows_rerun_and_retry(
    rate_limit_env: Env,
) -> None:
    """AC2 / QA-LIM-21: 4th burst run skips with errorCode and check-run; rerun/retry pass."""

    async def exercise() -> None:
        engine = rate_limit_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory() as session:
                await session.execute(text("TRUNCATE runs CASCADE"))
                # Seed 3 started webhook runs on PR_OPEN within the last 5 minutes.
                for minute in (1, 2, 3):
                    await _insert_run(
                        session,
                        code_change_id=PR_OPEN,
                        state="succeeded",
                        trigger="webhook",
                        started_at=_NOW - timedelta(minutes=minute),
                    )
                fourth_run = await _insert_run(
                    session,
                    code_change_id=PR_OPEN,
                    state="queued",
                    trigger="webhook",
                    started_at=None,
                    attempt=0,
                    head_sha=HEAD,
                )
                await session.commit()

            pipeline_calls: list[UUID] = []
            checks = _RecordingCheckRuns()

            async def pipeline(claimed: ClaimedAttempt) -> bool:
                pipeline_calls.append(claimed.run_id)
                return True

            worker = HandleReviewRun(
                uow_factory=lambda: SqlAlchemyRunLifecycleUnitOfWork(factory),
                pipeline=pipeline,
                retry_queue=RetryQueue(),
                check_runs=checks,
                worker_id="worker-pg-rate-limit",
                now=lambda: _NOW,
            )

            outcome = await worker.execute(fourth_run)
            assert outcome is DeliveryOutcome.ACK
            assert pipeline_calls == []
            assert len(checks.views) == 1
            assert checks.views[0][1].status == "completed"
            assert checks.views[0][1].conclusion == "skipped"
            assert checks.views[0][1].title == "AI-ревью пропущено"
            assert "Превышен лимит частоты запусков ревью" in checks.views[0][1].summary

            # Verify errorCode is visible via the run repository (API read model).
            detail = await SqlAlchemyRunRepository(factory, allow_unscoped=True).get_run(fourth_run)
            assert detail is not None
            assert detail.status == "skipped"
            assert detail.error_code == "rate_limited"

            # Rerun on the same saturated PR bypasses T5 rate limiting.
            async with factory() as session:
                rerun_id = await _insert_run(
                    session,
                    code_change_id=PR_OPEN,
                    state="queued",
                    trigger="rerun",
                    started_at=None,
                    attempt=0,
                    head_sha=HEAD,
                )
                await session.commit()

            rerun_outcome = await worker.execute(rerun_id)
            assert rerun_outcome is DeliveryOutcome.ACK
            assert pipeline_calls == [rerun_id]

            # Mark rerun finished and advance PR head so PR_OPEN can host a retry attempt >= 1.
            retry_head = "f" * 40
            async with factory() as session:
                await session.execute(
                    text("UPDATE runs SET state = 'succeeded', finished_at = :now WHERE id = :id"),
                    {"now": _NOW, "id": rerun_id},
                )
                await session.execute(
                    text("UPDATE code_changes SET head_sha = :head WHERE id = :id"),
                    {"head": retry_head, "id": PR_OPEN},
                )
                retry_id = await _insert_run(
                    session,
                    code_change_id=PR_OPEN,
                    state="queued",
                    trigger="webhook",
                    started_at=_NOW - timedelta(minutes=1),
                    attempt=1,
                    head_sha=retry_head,
                )
                await session.commit()

            retry_outcome = await worker.execute(retry_id)
            assert retry_outcome is DeliveryOutcome.ACK
            assert pipeline_calls == [rerun_id, retry_id]
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_rate_limit_partial_index_used_by_planner_and_migration_round_trips() -> None:
    """Verify ix_runs_started_at_rate_limits is used by Postgres planner and round-trips."""
    database_url = os.environ.get("TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip("set TEST_DATABASE_URL to run PostgreSQL integration tests")

    with migrated_connection(database_url, "pr_limits_idx") as conn:
        config = alembic_config()
        config.attributes["connection"] = conn

        version = conn.scalar(text("SELECT version_num FROM alembic_version"))
        assert version == "20261214_0073"
        indexes = {idx["name"] for idx in inspect(conn).get_indexes("runs", schema="pr_limits_idx")}
        assert "ix_runs_started_at_rate_limits" in indexes

        conn.execute(text("SET LOCAL enable_seqscan = off"))
        plan_json = conn.execute(
            text(
                """
                EXPLAIN (FORMAT JSON)
                SELECT
                    COUNT(*) FILTER (
                        WHERE r.code_change_id = :code_change_id
                          AND r.started_at > :cutoff_5m
                    ) AS pr_5m,
                    COUNT(*) FILTER (
                        WHERE r.code_change_id = :code_change_id
                          AND r.started_at > :cutoff_1h
                    ) AS pr_1h,
                    COUNT(*) FILTER (
                        WHERE cc.repository_id = :repository_id
                          AND r.started_at > :cutoff_1h
                    ) AS repo_1h,
                    COUNT(*) FILTER (
                        WHERE cc.repository_id = :repository_id
                    ) AS repo_24h,
                    COUNT(*) FILTER (
                        WHERE r.started_at > :cutoff_1h
                    ) AS ws_1h,
                    COUNT(*) AS ws_24h
                FROM runs r
                JOIN code_changes cc ON cc.id = r.code_change_id
                JOIN repositories repo ON repo.id = cc.repository_id
                JOIN provider_installations pi ON pi.id = repo.provider_installation_id
                WHERE pi.workspace_id = :workspace_id
                  AND r.id <> :current_run_id
                  AND r.started_at IS NOT NULL
                  AND r.started_at > :cutoff_24h
                  AND r.trigger IN ('webhook', 'manual')
                  AND r.state <> 'skipped'
                """
            ),
            {
                "workspace_id": WS_A,
                "repository_id": REPO_A,
                "code_change_id": PR_OPEN,
                "current_run_id": uuid4(),
                "cutoff_5m": _NOW - RATE_LIMIT_PR_5M_WINDOW,
                "cutoff_1h": _NOW - RATE_LIMIT_PR_1H_WINDOW,
                "cutoff_24h": _NOW - RATE_LIMIT_WORKSPACE_24H_WINDOW,
            },
        ).scalar_one()
        plan = json.loads(plan_json) if isinstance(plan_json, str) else plan_json
        assert _plan_uses_index(plan, "ix_runs_started_at_rate_limits"), plan
        conn.commit()

        command.downgrade(config, "20261110_0072")
        conn.commit()
        indexes = {idx["name"] for idx in inspect(conn).get_indexes("runs", schema="pr_limits_idx")}
        assert "ix_runs_started_at_rate_limits" not in indexes

        command.upgrade(config, "head")
        conn.commit()
        version = conn.scalar(text("SELECT version_num FROM alembic_version"))
        assert version == "20261214_0073"
        indexes = {idx["name"] for idx in inspect(conn).get_indexes("runs", schema="pr_limits_idx")}
        assert "ix_runs_started_at_rate_limits" in indexes
