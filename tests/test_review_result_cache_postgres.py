"""PostgreSQL integration checks for review-result cache tracing and claim scoping (#628)."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.modules.reviews.application.handle_review_run import ClaimedAttempt, HandleReviewRun
from app.modules.reviews.application.llm import RunCallContext
from app.modules.reviews.application.run_trace import TransactionalRunTrace
from app.modules.reviews.infrastructure.llm.gateway import (
    LlmGateway,
    StructuredTask,
)
from app.modules.reviews.infrastructure.llm.memory import InMemoryLlmCallTrace, InMemoryUsageLedger
from app.modules.reviews.infrastructure.llm.settings import GatewayPolicy, LlmSettings
from app.modules.reviews.infrastructure.llm.transport import ChatMessage, ResponseSchema
from app.modules.reviews.infrastructure.llm_call_trace import RunTraceLlmCalls
from app.modules.reviews.infrastructure.models import RunAction
from app.modules.reviews.infrastructure.run_lifecycle_store import (
    SqlAlchemyRunLifecycleStore,
    SqlAlchemyRunLifecycleUnitOfWork,
    SqlAlchemyRunTraceUnitOfWork,
)
from tests.llm_fakes import FakeClock, context_checkpoint
from tests.portal_postgres import NOW, REPO_A, REPO_B, RUN_ATTEMPTED, RUN_B, Env
from tests.review_result_cache_fakes import _MemoryCache, _model, _QueueTransport, _Spec
from tests.test_clean_without_text_result_postgres import result_env as result_env

_NOW = NOW + timedelta(seconds=1)


@pytest.mark.integration
def test_run_trace_llm_calls_writes_llm_result_cache_action_in_postgres(
    result_env: Env,
) -> None:
    source_run_id = uuid4()
    source_call_id = uuid4()
    source_manifest_id = uuid4()

    async def exercise() -> RunAction:
        engine = result_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state='running', attempt=1 WHERE id=:id"),
                    {"id": RUN_ATTEMPTED},
                )
            writer = RunTraceLlmCalls(
                TransactionalRunTrace(lambda: SqlAlchemyRunTraceUnitOfWork(factory))
            )
            await writer.record_result_cache_hit(
                RUN_ATTEMPTED,
                "review",
                started_at=_NOW,
                source_run_id=source_run_id,
                source_call_id=source_call_id,
                source_manifest_id=source_manifest_id,
            )
            async with factory() as session:
                row = (
                    await session.scalars(
                        select(RunAction).where(
                            RunAction.run_id == RUN_ATTEMPTED,
                            RunAction.tool == "llm.result_cache",
                        )
                    )
                ).one()
                return row
        finally:
            await engine.dispose()

    action = asyncio.run(exercise())
    assert action.request == {
        "operation": "review",
        "cache": "hit",
        "source_run_id": str(source_run_id),
        "source_call_id": str(source_call_id),
        "source_manifest_id": str(source_manifest_id),
    }
    assert action.response == {}


@pytest.mark.integration
def test_lock_for_claim_carries_repository_id_into_review_result_cache_key(
    result_env: Env,
) -> None:
    spec = _Spec(repository_id=REPO_A)
    task = StructuredTask(
        operation="review",
        messages=(
            ChatMessage(role="system", content="Rules"),
            ChatMessage(role="user", content="Diff"),
        ),
        schema=ResponseSchema("ReviewOutput", {"type": "object"}),
        validate=lambda raw: cast(dict[str, object], json.loads(raw)),
    )
    cache = _MemoryCache()

    async def exercise() -> tuple[UUID, list[str], dict[str, dict[str, Any]]]:
        engine = result_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        transport = _QueueTransport()
        transport.answers.extend(['{"n": 1}', '{"n": 2}'])
        gateway = LlmGateway(
            LlmSettings(primary=_model(spec.model, spec), fallback=None, policy=GatewayPolicy()),
            transport,
            InMemoryUsageLedger(),
            InMemoryLlmCallTrace(),
            checkpoint=context_checkpoint,
            clock=FakeClock(_NOW),
            result_cache=cache,
        )
        claimed_repositories: list[UUID] = []

        async def run_one(claimed: ClaimedAttempt) -> bool:
            assert claimed.repository_id is not None
            claimed_repositories.append(claimed.repository_id)
            ctx = RunCallContext(
                run_id=claimed.run_id,
                workspace_id=claimed.workspace_id,
                attempt=claimed.attempt,
                engine="fast",
                deadline=_NOW + timedelta(hours=1),
                prompt_version_id=claimed.prompt_version_id,
                repository_id=claimed.repository_id,
            )
            await gateway.generate(task, ctx)
            return True

        try:
            async with factory.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state='queued', worker_id=NULL WHERE id=:id"),
                    {"id": RUN_ATTEMPTED},
                )
            async with factory() as session:
                guard = await SqlAlchemyRunLifecycleStore(session).lock_for_claim(RUN_ATTEMPTED)
                assert guard is not None
                assert guard.repository_id == REPO_A
            await HandleReviewRun(
                uow_factory=lambda: SqlAlchemyRunLifecycleUnitOfWork(factory),
                pipeline=run_one,
                retry_queue=cast(Any, SimpleNamespace()),
                check_runs=None,
                worker_id="worker-628",
                now=lambda: _NOW,
            ).execute(RUN_ATTEMPTED)

            # REPO_B / RUN_B is already seeded on another repository and does not hit REPO_A's key.
            async with factory.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state='queued', worker_id=NULL WHERE id=:id"),
                    {"id": RUN_B},
                )
            await HandleReviewRun(
                uow_factory=lambda: SqlAlchemyRunLifecycleUnitOfWork(factory),
                pipeline=run_one,
                retry_queue=cast(Any, SimpleNamespace()),
                check_runs=None,
                worker_id="worker-628",
                now=lambda: _NOW,
            ).execute(RUN_B)
            assert claimed_repositories == [REPO_A, REPO_B]
            return claimed_repositories[0], list(cache.sets), dict(cache.values)
        finally:
            await engine.dispose()

    claimed_repo, cache_sets, values = asyncio.run(exercise())
    assert claimed_repo == REPO_A
    assert len(cache_sets) == 2
    assert cache_sets[0] != cache_sets[1]
    assert values[cache_sets[0]]["answer"] == {"n": 1}
    assert values[cache_sets[1]]["answer"] == {"n": 2}
