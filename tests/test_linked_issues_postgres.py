"""Integration tests for ``run_linked_issues`` persistence and retention (#433 Part 1)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.reviews.application.linked_issues import LinkedIssueSnapshotItem
from app.modules.reviews.application.run_data_retention import PurgeExpiredRunData
from app.modules.reviews.infrastructure.models import ContextPayload, Run, RunLinkedIssues
from app.modules.reviews.infrastructure.run_data_retention import (
    SqlAlchemyRunDataRetentionUnitOfWork,
)
from app.modules.reviews.infrastructure.run_linked_issues_store import (
    SqlAlchemyRunLinkedIssuesUnitOfWork,
)
from tests.portal_postgres import RUN_DONE, Env

pytestmark = pytest.mark.integration
pytest_plugins = ("tests.portal_postgres",)

_NOW = datetime(2026, 12, 30, 12, 0, tzinfo=UTC)
_OLD = _NOW - timedelta(days=91)


def test_linked_issues_store_first_attempt_wins_and_retention_purges_even_summary_only(
    portal_env: Env,
) -> None:
    async def scenario() -> None:
        engine = portal_env.engine()
        factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            engine, expire_on_commit=False
        )
        try:
            first = (
                LinkedIssueSnapshotItem(
                    repository_full_name="octo/app",
                    number=7,
                    title="Original",
                    body="Original body",
                    truncated=False,
                    url="https://github.com/octo/app/issues/7",
                    source="closing_reference",
                ),
            )
            later = (
                LinkedIssueSnapshotItem(
                    repository_full_name="octo/app",
                    number=7,
                    title="Edited",
                    body="Edited body",
                    truncated=False,
                    url="https://github.com/octo/app/issues/7",
                    source="description",
                ),
            )
            async with SqlAlchemyRunLinkedIssuesUnitOfWork(factory) as uow:
                assert await uow.linked_issues.load_linked_issues(RUN_DONE) is None
                saved = await uow.linked_issues.save_linked_issues(RUN_DONE, first)
                assert saved == first
                await uow.commit()

            async with SqlAlchemyRunLinkedIssuesUnitOfWork(factory) as uow:
                raced = await uow.linked_issues.save_linked_issues(RUN_DONE, later)
                assert raced == first
                await uow.commit()

            async with factory() as session:
                await session.execute(
                    text("UPDATE runs SET finished_at = :ts, data_purged_at = NULL WHERE id = :id"),
                    {"ts": _OLD, "id": RUN_DONE},
                )
                session.add(
                    ContextPayload(
                        run_id=RUN_DONE,
                        schema_version=2,
                        summary={"status": "summary_only", "summary_only_stop": True},
                    )
                )
                await session.commit()

            remains = await PurgeExpiredRunData(
                uow=lambda: SqlAlchemyRunDataRetentionUnitOfWork(factory),
                retention=timedelta(days=90),
                now=lambda: _NOW,
            ).run(10.0)
            assert remains is False

            async with factory() as session:
                assert (
                    await session.scalar(
                        select(RunLinkedIssues.run_id).where(RunLinkedIssues.run_id == RUN_DONE)
                    )
                    is None
                )
                # summary_only context_payload stays while linked issue text is purged.
                assert (
                    await session.scalar(
                        select(ContextPayload.run_id).where(ContextPayload.run_id == RUN_DONE)
                    )
                    == RUN_DONE
                )
                assert await session.scalar(select(Run.data_purged_at).where(Run.id == RUN_DONE))
        finally:
            await engine.dispose()

    asyncio.run(scenario())
