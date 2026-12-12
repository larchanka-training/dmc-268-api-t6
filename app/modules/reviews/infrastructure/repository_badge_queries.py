"""The read behind the public badge (#454): it takes no ``AuthScope`` and needs none."""

from __future__ import annotations

from dataclasses import dataclass
from typing import cast
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.infrastructure.db.enums import RunState
from app.modules.repositories.application.repository_visibility import VISIBILITY_MAX_AGE
from app.modules.repositories.infrastructure.models import ProviderInstallation, Repository
from app.modules.reviews.application.repository_badge import BadgeRun
from app.modules.reviews.infrastructure.models import CodeChange, Finding, Run
from app.modules.reviews.infrastructure.run_repository import SqlAlchemyRunRepository
from app.modules.reviews.infrastructure.saved_review_results import load_review_results


@dataclass(frozen=True)
class _SucceededRun:
    id: UUID
    head_sha: str
    summary_only: bool


async def public_github_repository_id(session: AsyncSession, full_name: str) -> UUID | None:
    """The one live GitHub row with this name, when it is confirmed public.

    Two live rows share a name only when one still holds the old name of a renamed
    repository. Nothing proves which was asked for, so neither answers (#454).
    """
    repositories = (
        await session.execute(
            select(
                Repository.id,
                Repository.private,
                (Repository.private_observed_at > func.now() - VISIBILITY_MAX_AGE).label("fresh"),
            )
            .join(
                ProviderInstallation,
                Repository.provider_installation_id == ProviderInstallation.id,
            )
            .where(
                func.lower(Repository.full_name) == full_name.lower(),
                ProviderInstallation.provider == "github",
                # Without the App no event says the repository went private.
                ProviderInstallation.deleted_at.is_(None),
                Repository.installation_available.is_(True),
            )
            .limit(2)
        )
    ).all()
    if len(repositories) != 1 or repositories[0].private is not False or not repositories[0].fresh:
        return None
    return cast(UUID, repositories[0].id)


class SqlAlchemyRepositoryBadgeQueries:
    """The rule of who may see what is here and only here: public GitHub repositories."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def latest_succeeded_run(self, full_name: str) -> BadgeRun | None:
        async with self._session_factory() as session:
            repository_id = await self._public_repository_id(session, full_name)
            if repository_id is None:
                return None
            run = await self._latest_run(session, repository_id, None)
            if run is None:
                return None
            return await self._badge_run(session, run)

    async def latest_succeeded_pull_run(self, full_name: str, number: int) -> BadgeRun | None:
        """The same public repository as the README badge, limited to this pull request."""
        async with self._session_factory() as session:
            repository_id = await self._public_repository_id(session, full_name)
            if repository_id is None:
                return None
            run = await self._latest_run(session, repository_id, number)
            if run is None:
                return None
            return await self._badge_run(session, run)

    async def _public_repository_id(self, session: AsyncSession, full_name: str) -> UUID | None:
        return await public_github_repository_id(session, full_name)

    async def _latest_run(
        self, session: AsyncSession, repository_id: UUID, number: int | None
    ) -> _SucceededRun | None:
        conditions = [
            CodeChange.repository_id == repository_id,
            Run.state == RunState.SUCCEEDED,
        ]
        if number is not None:
            conditions.append(CodeChange.external_number == number)
        row = (
            await session.execute(
                select(
                    Run.id,
                    Run.head_sha,
                    SqlAlchemyRunRepository._summary_only_projection().label("summary_only"),
                )
                .join(CodeChange, CodeChange.id == Run.code_change_id)
                .where(*conditions)
                .order_by(Run.finished_at.desc().nulls_last(), Run.id.desc())
                .limit(1)
            )
        ).one_or_none()
        if row is None:
            return None
        return _SucceededRun(row.id, row.head_sha, bool(row.summary_only))

    async def _badge_run(self, session: AsyncSession, run: _SucceededRun) -> BadgeRun:
        severities = [
            severity.value
            for severity in await session.scalars(
                select(Finding.severity).where(
                    Finding.run_id == run.id,
                    Finding.published.is_(True),
                    Finding.drop_reason.is_(None),
                )
            )
        ]
        results = await load_review_results(session, {run.id: run.head_sha}, {run.id: severities})
        return BadgeRun(run.summary_only, tuple(severities), results.get(run.id))
