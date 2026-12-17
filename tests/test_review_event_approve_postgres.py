"""PostgreSQL integration tests for ``reviewEvent=APPROVE`` (#463)."""

from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime
from functools import partial
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.pool import NullPool

from alembic import command
from app.modules.auth.application.scope import AuthScope
from app.modules.repositories.application.repository_settings import (
    RepositorySettingsChange,
    UnsupportedRepositorySetting,
    UpdateRepository,
)
from app.modules.repositories.infrastructure.repository_settings import (
    SqlAlchemyRepositorySettingsUnitOfWork,
)
from app.modules.reviews.application.check_runs import check_run_view
from app.modules.reviews.application.queue_messages import ReviewPublishPointer
from app.modules.reviews.application.run_trace import TransactionalRunTrace
from app.modules.reviews.application.store_review_output import StoreReviewOutput
from app.modules.reviews.infrastructure.review_output_unit_of_work import (
    SqlAlchemyReviewOutputUnitOfWork,
)
from app.modules.reviews.infrastructure.run_lifecycle_store import (
    SqlAlchemyRunLifecycleStore,
    SqlAlchemyRunTraceUnitOfWork,
)
from tests.portal_postgres import HEAD, REPO_A, RUN_ATTEMPTED, WS_A, Env, api, scalar
from tests.run_coverage_fakes import code_snapshot
from tests.template_database import alembic_config
from tests.test_clean_without_text_result_postgres import prepare_result
from tests.verifier_pipeline_fakes import NullSuggestionParser

pytest_plugins = ("tests.portal_postgres",)

_PATH = "src/app.py"


class _RecordingQueue:
    def __init__(self) -> None:
        self.pointers: list[ReviewPublishPointer] = []

    async def publish_review(self, pointer: ReviewPublishPointer) -> None:
        self.pointers.append(pointer)


@pytest.mark.integration
def test_patch_and_bitbucket_rejection_for_review_event_approve_in_postgres(
    portal_env: Env,
) -> None:
    with api(portal_env, AuthScope(42, (WS_A,))) as (client, factory):
        patched = client.patch(f"/api/repos/{REPO_A}", json={"reviewEvent": "APPROVE"})
        assert patched.status_code == 200
        assert patched.json()["reviewEvent"] == "APPROVE"
        assert client.get(f"/api/repos/{REPO_A}").json()["reviewEvent"] == "APPROVE"
        stored = scalar(
            factory, "SELECT review_event::text FROM repositories WHERE id = :id", id=REPO_A
        )
        assert tuple(stored) == ("approve",)

        # Bitbucket repository must reject APPROVE with bitbucket_review_event_unsupported.
        bb_install = uuid4()
        bb_repo = uuid4()

        async def seed_bitbucket() -> None:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "INSERT INTO provider_installations "
                        "(id, workspace_id, provider, external_id, metadata) "
                        "VALUES (:id, :ws, 'bitbucket', 909001, '{}'::jsonb)"
                    ),
                    {"id": bb_install, "ws": WS_A},
                )
                await session.execute(
                    text(
                        "INSERT INTO repositories "
                        "(id, provider_installation_id, workspace_id, external_id, full_name, "
                        "default_branch, web_url, enabled) "
                        "VALUES (:id, :inst, :ws, 909002, 'bb/repo', 'main', "
                        "'https://bitbucket.org/bb/repo', true)"
                    ),
                    {"id": bb_repo, "inst": bb_install, "ws": WS_A},
                )

        asyncio.run(seed_bitbucket())

        async def reject_bitbucket() -> None:
            uow_factory = partial(
                SqlAlchemyRepositorySettingsUnitOfWork,
                factory,
                scope=None,
                allow_unscoped=True,
            )
            with pytest.raises(
                UnsupportedRepositorySetting, match="bitbucket_review_event_unsupported"
            ):
                await UpdateRepository(uow_factory).execute(
                    bb_repo, RepositorySettingsChange(review_event="APPROVE")
                )

        asyncio.run(reject_bitbucket())
        bb_stored = scalar(
            factory, "SELECT review_event::text FROM repositories WHERE id = :id", id=bb_repo
        )
        assert tuple(bb_stored) == ("comment",)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("severity", "missing_patch", "expected_event", "expected_verdict", "expected_conclusion"),
    [
        (None, False, "APPROVE", "clean", "success"),
        (None, True, "COMMENT", None, "neutral"),
        ("high", False, "REQUEST_CHANGES", "blocking", "failure"),
        ("medium", False, "COMMENT", "attention", "success"),
    ],
    ids=[
        "clean-complete-approves",
        "clean-partial-comments",
        "blocking-requests-changes",
        "attention-comments",
    ],
)
def test_repository_with_approve_selects_event_per_run_verdict_and_conclusion(
    portal_env: Env,
    severity: str | None,
    missing_patch: bool,
    expected_event: str,
    expected_verdict: str | None,
    expected_conclusion: str,
) -> None:
    engine = portal_env.engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    queue = _RecordingQueue()
    trace = TransactionalRunTrace(partial(SqlAlchemyRunTraceUnitOfWork, factory))

    findings = (
        []
        if severity is None
        else [
            {
                "path": _PATH,
                "line": 1,
                "start_line": None,
                "severity": severity,
                "category": "correctness",
                "title": "Check charge result",
                "body": "Verify charge result.",
                "suggestion": None,
                "confidence": 0.9,
                "rule_name": None,
            }
        ]
    )
    answer: dict[str, object] = {
        "findings": findings,
        "summary": {
            "problem": "None." if severity is None else "Issue found.",
            "done_well": "Small diff.",
            "effort": "small",
        },
    }

    async def scenario() -> tuple[str, str | None, str | None]:
        try:
            async with factory.begin() as session:
                await session.execute(
                    text("UPDATE repositories SET review_event = 'approve' WHERE id = :repo"),
                    {"repo": REPO_A},
                )
            snapshot = code_snapshot()
            await prepare_result(factory, [snapshot], stale=missing_patch)

            stored = await StoreReviewOutput(
                lambda: SqlAlchemyReviewOutputUnitOfWork(factory),
                queue,
                worker_id="worker",
                expected_attempt=1,
                run_url=lambda _: None,
                parser=NullSuggestionParser(),
            ).execute(RUN_ATTEMPTED, answer)
            assert stored is True
            assert len(queue.pointers) == 1
            chosen_event = queue.pointers[0].review_event

            await trace.record(
                RUN_ATTEMPTED,
                "github.publish_review",
                {
                    "head_sha": HEAD,
                    "findings_hash": queue.pointers[0].findings_hash,
                    "review_event": chosen_event,
                    "inline_count": len(findings),
                    "try": 1,
                },
                {"github_review_id": 701},
                datetime.now(UTC),
                5,
            )
            async with SqlAlchemyReviewOutputUnitOfWork(factory) as uow:
                await uow.reviews.mark_review_published(RUN_ATTEMPTED)
                await uow.commit()
            async with factory() as session:
                report = await SqlAlchemyRunLifecycleStore(session).check_run_report(RUN_ATTEMPTED)
            assert report is not None
            return chosen_event, report.verdict, check_run_view(report).conclusion
        finally:
            await engine.dispose()

    assert asyncio.run(scenario()) == (expected_event, expected_verdict, expected_conclusion)


@pytest.mark.integration
def test_migration_0076_upgrade_and_downgrade_guard_on_empty_database() -> None:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip("set TEST_DATABASE_URL to run PostgreSQL integration tests")
    fresh_db = f"mig0076_{uuid4().hex}"
    admin_engine = create_engine(database_url, isolation_level="AUTOCOMMIT", poolclass=NullPool)
    with admin_engine.connect() as admin_conn:
        admin_conn.execute(text(f'CREATE DATABASE "{fresh_db}"'))
    try:
        fresh_url = (
            make_url(database_url).set(database=fresh_db).render_as_string(hide_password=False)
        )
        sync_engine = create_engine(fresh_url, poolclass=NullPool)
        try:
            with sync_engine.connect() as conn:
                # Pass an explicit connection so alembic/env.py skips fileConfig(), which
                # otherwise disables existing module loggers across subsequent tests.
                config = alembic_config()
                config.attributes["connection"] = conn
                command.upgrade(config, "head")
                conn.commit()

                ws = uuid4()
                inst = uuid4()
                repo = uuid4()
                conn.execute(
                    text(
                        "INSERT INTO workspaces (id, name, daily_budget_usd) VALUES (:id, 'w', 10)"
                    ),
                    {"id": ws},
                )
                conn.execute(
                    text(
                        "INSERT INTO provider_installations "
                        "(id, workspace_id, provider, external_id, metadata) "
                        "VALUES (:id, :ws, 'github', 777001, '{}'::jsonb)"
                    ),
                    {"id": inst, "ws": ws},
                )
                conn.execute(
                    text(
                        "INSERT INTO repositories "
                        "(id, provider_installation_id, workspace_id, external_id, "
                        "full_name, default_branch, web_url, review_event) "
                        "VALUES (:id, :inst, :ws, 777002, 'o/r', 'main', "
                        "'https://github.com/o/r', 'approve')"
                    ),
                    {"id": repo, "inst": inst, "ws": ws},
                )
                conn.commit()

                with pytest.raises(RuntimeError, match="Cannot downgrade 20261217_0076"):
                    command.downgrade(config, "20261215_0075")
                conn.rollback()

                conn.execute(text("UPDATE repositories SET review_event = 'comment'"))
                conn.commit()

                command.downgrade(config, "20261215_0075")
                conn.commit()
                command.upgrade(config, "head")
                conn.commit()
        finally:
            sync_engine.dispose()
    finally:
        with admin_engine.connect() as admin_conn:
            admin_conn.execute(text(f'DROP DATABASE IF EXISTS "{fresh_db}" WITH (FORCE)'))
        admin_engine.dispose()
