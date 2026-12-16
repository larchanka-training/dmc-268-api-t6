"""Explicit ``summary_only_stop`` marker, SQL/Python parity, and migration (#313, #627)."""

from __future__ import annotations

import asyncio
import json

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from alembic import command
from app.modules.auth.application.scope import AuthScope
from app.modules.reviews.application.check_runs import check_run_view, is_summary_only_stop
from app.modules.reviews.application.get_run_diff import DiffSnapshot, StoreDiffSnapshot
from app.modules.reviews.application.prepare_policy_snapshot import PreparePolicySnapshot
from app.modules.reviews.application.prompt_budget import LegacyTokenCounter
from app.modules.reviews.application.review_context import BuildReviewContext, SummaryOnlyReview
from app.modules.reviews.application.review_context_stage import (
    ReviewContextStage,
)
from app.modules.reviews.application.run_trace import TransactionalRunTrace
from app.modules.reviews.application.store_review_output import StoreReviewOutput
from app.modules.reviews.infrastructure.models import CodeChangeDiff, ContextPayload
from app.modules.reviews.infrastructure.policy_snapshot_unit_of_work import (
    SqlAlchemyPolicySnapshotUnitOfWork,
)
from app.modules.reviews.infrastructure.pull_request_queries import SqlAlchemyPullRequestQueries
from app.modules.reviews.infrastructure.review_output_unit_of_work import (
    SqlAlchemyReviewOutputUnitOfWork,
)
from app.modules.reviews.infrastructure.run_lifecycle_store import (
    SqlAlchemyRunLifecycleStore,
    SqlAlchemyRunTraceUnitOfWork,
)
from app.modules.reviews.infrastructure.run_processing_unit_of_work import (
    SqlAlchemyRunProcessingUnitOfWork,
)
from app.modules.reviews.infrastructure.run_repository import SqlAlchemyRunRepository
from tests.clean_without_text_fakes import answer
from tests.portal_postgres import (
    HEAD,
    PR_NEW,
    REPO_A,
    RUN_ATTEMPTED,
    RUN_CLOSED,
    RUN_DONE,
    WS_A,
    Env,
    api,
)
from tests.run_coverage_fakes import empty_snapshot
from tests.test_clean_without_text_acceptance_postgres import RevisionSource, checkpoint
from tests.test_clean_without_text_result_postgres import result_env as result_env
from tests.test_review_context_stage import Parser, Policy, Vcs
from tests.test_severity_threshold_postgres import RecordingQueue
from tests.verifier_pipeline_fakes import NullSuggestionParser

_PATCH = "@@ -1 +1 @@\n-old\n+new"


def _masked() -> DiffSnapshot:
    return DiffSnapshot(
        "generated/vendor.js",
        _PATCH,
        "a" * 40,
        additions=1,
        deletions=1,
        changes=2,
    )


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        pytest.param(
            {
                "status": "summary_only",
                "reason": "diff_inventory_incomplete",
                "summary_only_stop": True,
                "blocks": [],
            },
            True,
            id="marked-stop",
        ),
        pytest.param(
            {
                "status": "summary_only",
                "reason": "diff_inventory_incomplete",
                "summary_only_stop": True,
                "reviewable_lines": 0,
                "blocks": [],
            },
            True,
            id="marked-stop-even-with-reviewable-lines",
        ),
        pytest.param(
            {
                "status": "summary_only",
                "reason": "no_reviewable_files",
                "reviewable_lines": 0,
                "blocks": [],
            },
            False,
            id="builder-payload",
        ),
        pytest.param(
            {
                "status": "summary_only",
                "reason": "diff_inventory_incomplete",
                "blocks": [],
            },
            False,
            id="unmarked-without-reviewable-lines",
        ),
        pytest.param(
            {"status": "summary_only", "summary_only_stop": "true"},
            False,
            id="string-true-rejected",
        ),
        pytest.param(
            {"status": "summary_only", "summary_only_stop": False},
            False,
            id="boolean-false-rejected",
        ),
        pytest.param(
            {"status": "review", "summary_only_stop": True},
            False,
            id="non-summary-status",
        ),
        pytest.param({"status": "review", "reason": None}, False, id="review-status"),
        pytest.param(None, False, id="none"),
    ],
)
def test_is_summary_only_stop_requires_explicit_boolean_marker(
    payload: object, expected: bool
) -> None:
    assert is_summary_only_stop(payload) is expected


@pytest.mark.integration
@pytest.mark.parametrize(
    "files",
    [
        pytest.param((_masked(),), id="mask"),
        pytest.param((empty_snapshot(),), id="empty"),
        pytest.param((_masked(), empty_snapshot()), id="mask-and-empty"),
    ],
)
def test_incomplete_withheld_files_publish_summary_only(
    result_env: Env, files: tuple[DiffSnapshot, ...]
) -> None:
    async def exercise() -> None:
        engine = result_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        scope = AuthScope(42, (WS_A,))
        try:
            async with factory.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state='running', worker_id='worker' WHERE id=:run"),
                    {"run": RUN_ATTEMPTED},
                )
            async with SqlAlchemyRunProcessingUnitOfWork(factory) as processing:
                await StoreDiffSnapshot(processing.repository).execute(
                    run_id=RUN_ATTEMPTED,
                    code_change_id=PR_NEW,
                    head_sha=HEAD,
                    files=list(files),
                    excluded=lambda item: item.filename.startswith("generated/"),
                )
                await processing.commit()
            trace = TransactionalRunTrace(lambda: SqlAlchemyRunTraceUnitOfWork(factory))
            stage = ReviewContextStage(
                runs=SqlAlchemyRunRepository(factory, scope=scope),
                checkpoint=checkpoint,
                vcs=Vcs(head_sha=HEAD, files_changed=len(files) + 1),
                merge_base=Vcs(head_sha=HEAD),
                prepare_policy=PreparePolicySnapshot(
                    uow_factory=lambda: SqlAlchemyPolicySnapshotUnitOfWork(factory),
                    source_factory=lambda _pins: Policy(),
                ),
                context_builder=lambda _run: BuildReviewContext(
                    source=RevisionSource(), parser=Parser(), counter=LegacyTokenCounter()
                ),
                trace=trace,
                payloads=trace,
            )
            with pytest.raises(SummaryOnlyReview):
                await stage.run(RUN_ATTEMPTED)
            async with factory() as session:
                rows = (
                    await session.scalars(
                        select(CodeChangeDiff).where(CodeChangeDiff.run_id == RUN_ATTEMPTED)
                    )
                ).all()
                stored = await session.scalar(
                    select(ContextPayload.summary).where(ContextPayload.run_id == RUN_ATTEMPTED)
                )
            assert rows
            assert all(row.summary_only is False for row in rows)
            assert isinstance(stored, dict)
            assert stored["status"] == "summary_only"
            assert stored["reason"] == "diff_inventory_incomplete"
            assert stored["summary_only_stop"] is True
            assert "reviewable_lines" not in stored
            queue = RecordingQueue()
            assert await StoreReviewOutput(
                lambda: SqlAlchemyReviewOutputUnitOfWork(factory),
                queue,
                worker_id="worker",
                expected_attempt=1,
                run_url=lambda _: None,
                parser=NullSuggestionParser(),
            ).execute(RUN_ATTEMPTED, answer())
            async with SqlAlchemyReviewOutputUnitOfWork(factory) as uow:
                await uow.reviews.mark_review_published(RUN_ATTEMPTED)
                await uow.commit()
            pulls = await SqlAlchemyPullRequestQueries(factory, scope=scope).list_pulls(
                REPO_A, state="open", cursor=None, limit=20
            )
            async with factory() as session:
                report = await SqlAlchemyRunLifecycleStore(session).check_run_report(RUN_ATTEMPTED)
            assert pulls is not None and report is not None
            latest = next(item.latest_run for item in pulls if item.number == 3)
            assert latest is not None
            assert latest.summary_only is True
            assert report.summary_only is True
            assert report.summary_reason == "diff_inventory_incomplete"
            assert report.verdict is None
            view = check_run_view(report)
            assert view.title == "AI-ревью: только сводка"
            assert view.conclusion == "neutral"
            assert "список изменённых файлов неполон" in view.summary
        finally:
            await engine.dispose()

    asyncio.run(exercise())
    with api(result_env, AuthScope(42, (WS_A,))) as (client, _factory):
        detail = client.get(f"/api/runs/{RUN_ATTEMPTED}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["status"] == "succeeded"
    assert body["summaryOnly"] is True
    assert body["verdict"] is None


@pytest.mark.integration
def test_summary_only_status_without_stop_marker_is_not_summary_only_in_sql_and_api(
    result_env: Env,
) -> None:
    """Dropping the ``summary_only_stop`` predicate from SQL turns builder/unmarked rows true."""

    async def exercise() -> None:
        engine = result_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        scope = AuthScope(42, (WS_A,))
        try:
            async with factory.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state='succeeded' WHERE id = ANY(:ids)"),
                    {"ids": [RUN_DONE, RUN_CLOSED, RUN_ATTEMPTED]},
                )
                session.add_all(
                    [
                        ContextPayload(
                            run_id=RUN_DONE,
                            schema_version=2,
                            summary={
                                "status": "summary_only",
                                "reason": "no_reviewable_files",
                                "reviewable_lines": 0,
                                "blocks": [],
                            },
                        ),
                        ContextPayload(
                            run_id=RUN_CLOSED,
                            schema_version=2,
                            summary={
                                "status": "summary_only",
                                "reason": "diff_inventory_incomplete",
                                "blocks": [],
                            },
                        ),
                        ContextPayload(
                            run_id=RUN_ATTEMPTED,
                            schema_version=2,
                            summary={
                                "status": "summary_only",
                                "reason": "diff_inventory_incomplete",
                                "summary_only_stop": True,
                                "blocks": [],
                            },
                        ),
                    ]
                )
            pulls = await SqlAlchemyPullRequestQueries(factory, scope=scope).list_pulls(
                REPO_A, state="all", cursor=None, limit=20
            )
            assert pulls is not None
            by_run = {
                item.latest_run.id: item.latest_run.summary_only
                for item in pulls
                if item.latest_run is not None
            }
            assert by_run[RUN_DONE] is False
            assert by_run[RUN_CLOSED] is False
            assert by_run[RUN_ATTEMPTED] is True

            async with factory() as session:
                store = SqlAlchemyRunLifecycleStore(session)
                done_report = await store.check_run_report(RUN_DONE)
                closed_report = await store.check_run_report(RUN_CLOSED)
                attempted_report = await store.check_run_report(RUN_ATTEMPTED)
            assert done_report is not None and done_report.summary_only is False
            assert closed_report is not None and closed_report.summary_only is False
            assert attempted_report is not None and attempted_report.summary_only is True
        finally:
            await engine.dispose()

    asyncio.run(exercise())
    with api(result_env, AuthScope(42, (WS_A,))) as (client, _factory):
        listed = client.get("/api/runs")
        assert listed.status_code == 200
        list_flags = {item["id"]: item["summaryOnly"] for item in listed.json()["items"]}
        assert list_flags[str(RUN_DONE)] is False
        assert list_flags[str(RUN_CLOSED)] is False
        assert list_flags[str(RUN_ATTEMPTED)] is True

        for run_id, expected in (
            (RUN_DONE, False),
            (RUN_CLOSED, False),
            (RUN_ATTEMPTED, True),
        ):
            detail = client.get(f"/api/runs/{run_id}")
            assert detail.status_code == 200
            assert detail.json()["summaryOnly"] is expected

    # Non-boolean "true" and boolean False must also stay False in SQL and API
    # (catches mutating `= 'true'::jsonb` into a bare key-existence check).
    async def exercise_non_true_values() -> None:
        engine = result_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        scope = AuthScope(42, (WS_A,))
        try:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE context_payloads SET summary = CAST(:body AS jsonb) "
                        "WHERE run_id = :run"
                    ),
                    {
                        "run": RUN_DONE,
                        "body": json.dumps(
                            {
                                "status": "summary_only",
                                "reason": "diff_inventory_incomplete",
                                "summary_only_stop": "true",
                                "blocks": [],
                            }
                        ),
                    },
                )
                await session.execute(
                    text(
                        "UPDATE context_payloads SET summary = CAST(:body AS jsonb) "
                        "WHERE run_id = :run"
                    ),
                    {
                        "run": RUN_CLOSED,
                        "body": json.dumps(
                            {
                                "status": "summary_only",
                                "reason": "diff_inventory_incomplete",
                                "summary_only_stop": False,
                                "blocks": [],
                            }
                        ),
                    },
                )
            pulls = await SqlAlchemyPullRequestQueries(factory, scope=scope).list_pulls(
                REPO_A, state="all", cursor=None, limit=20
            )
            assert pulls is not None
            by_run = {
                item.latest_run.id: item.latest_run.summary_only
                for item in pulls
                if item.latest_run is not None
            }
            assert by_run[RUN_DONE] is False
            assert by_run[RUN_CLOSED] is False
            assert by_run[RUN_ATTEMPTED] is True
        finally:
            await engine.dispose()

    asyncio.run(exercise_non_true_values())
    with api(result_env, AuthScope(42, (WS_A,))) as (client, _factory):
        for run_id, expected in (
            (RUN_DONE, False),
            (RUN_CLOSED, False),
            (RUN_ATTEMPTED, True),
        ):
            detail = client.get(f"/api/runs/{run_id}")
            assert detail.status_code == 200
            assert detail.json()["summaryOnly"] is expected


@pytest.mark.integration
def test_migration_backfills_legacy_stop_rows_and_preserves_summary_only_flag(
    result_env: Env,
) -> None:
    """A pre-#627 stop row keeps ``summaryOnly: true`` in API and check-run after upgrade."""
    sync_engine = create_engine(result_env.database_url)
    try:
        with sync_engine.connect() as connection:
            connection.execute(text(f'SET search_path TO "{result_env.schema}"'))
            connection.commit()
            config = Config("alembic.ini")
            config.attributes["connection"] = connection

            command.downgrade(config, "20261213_0073")
            connection.execute(
                text("UPDATE runs SET state='succeeded' WHERE id = ANY(:ids)"),
                {"ids": [RUN_ATTEMPTED, RUN_DONE]},
            )
            connection.execute(
                text(
                    "INSERT INTO context_payloads (id, run_id, schema_version, summary) "
                    "VALUES "
                    "(gen_random_uuid(), :stop_run, 2, CAST(:stop_summary AS jsonb)), "
                    "(gen_random_uuid(), :builder_run, 2, CAST(:builder_summary AS jsonb))"
                ),
                {
                    "stop_run": RUN_ATTEMPTED,
                    "stop_summary": json.dumps(
                        {
                            "status": "summary_only",
                            "reason": "diff_inventory_incomplete",
                            "blocks": [],
                        }
                    ),
                    "builder_run": RUN_DONE,
                    "builder_summary": json.dumps(
                        {
                            "status": "summary_only",
                            "reason": "no_reviewable_files",
                            "reviewable_lines": 0,
                            "blocks": [],
                        }
                    ),
                },
            )
            connection.commit()

            command.upgrade(config, "head")
            connection.commit()

            stop_summary = connection.scalar(
                text("SELECT summary FROM context_payloads WHERE run_id = :run"),
                {"run": RUN_ATTEMPTED},
            )
            builder_summary = connection.scalar(
                text("SELECT summary FROM context_payloads WHERE run_id = :run"),
                {"run": RUN_DONE},
            )
            assert isinstance(stop_summary, dict)
            assert stop_summary["summary_only_stop"] is True
            assert isinstance(builder_summary, dict)
            assert "summary_only_stop" not in builder_summary
    finally:
        sync_engine.dispose()

    async def verify_readers() -> None:
        engine = result_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        scope = AuthScope(42, (WS_A,))
        try:
            pulls = await SqlAlchemyPullRequestQueries(factory, scope=scope).list_pulls(
                REPO_A, state="all", cursor=None, limit=20
            )
            assert pulls is not None
            by_run = {
                item.latest_run.id: item.latest_run.summary_only
                for item in pulls
                if item.latest_run is not None
            }
            assert by_run[RUN_ATTEMPTED] is True
            assert by_run[RUN_DONE] is False

            async with factory() as session:
                store = SqlAlchemyRunLifecycleStore(session)
                stop_report = await store.check_run_report(RUN_ATTEMPTED)
                builder_report = await store.check_run_report(RUN_DONE)
            assert stop_report is not None and stop_report.summary_only is True
            assert stop_report.summary_reason == "diff_inventory_incomplete"
            assert builder_report is not None and builder_report.summary_only is False
        finally:
            await engine.dispose()

    asyncio.run(verify_readers())
    with api(result_env, AuthScope(42, (WS_A,))) as (client, _factory):
        stop_detail = client.get(f"/api/runs/{RUN_ATTEMPTED}")
        builder_detail = client.get(f"/api/runs/{RUN_DONE}")
    assert stop_detail.status_code == 200
    assert stop_detail.json()["summaryOnly"] is True
    assert stop_detail.json()["verdict"] is None
    assert builder_detail.status_code == 200
    assert builder_detail.json()["summaryOnly"] is False

    # Verify downgrade + re-upgrade round-trip stays clean with backfilled rows present.
    sync_engine = create_engine(result_env.database_url)
    try:
        with sync_engine.connect() as connection:
            connection.execute(text(f'SET search_path TO "{result_env.schema}"'))
            connection.commit()
            config = Config("alembic.ini")
            config.attributes["connection"] = connection
            command.downgrade(config, "20261213_0073")
            command.upgrade(config, "head")
            connection.commit()
            re_stop = connection.scalar(
                text("SELECT summary FROM context_payloads WHERE run_id = :run"),
                {"run": RUN_ATTEMPTED},
            )
            re_builder = connection.scalar(
                text("SELECT summary FROM context_payloads WHERE run_id = :run"),
                {"run": RUN_DONE},
            )
            assert isinstance(re_stop, dict) and re_stop["summary_only_stop"] is True
            assert isinstance(re_builder, dict) and "summary_only_stop" not in re_builder
    finally:
        sync_engine.dispose()
