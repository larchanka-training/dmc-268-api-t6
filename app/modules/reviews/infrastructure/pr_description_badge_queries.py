"""Whether a published GitHub run may edit the pull request description (#455)."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.application.github_repository_name import is_github_repository_full_name
from app.modules.repositories.application.repository_visibility import VISIBILITY_MAX_AGE
from app.modules.repositories.infrastructure.models import ProviderInstallation, Repository
from app.modules.reviews.application.pr_description_badge import PrDescriptionBadgeTarget
from app.modules.reviews.infrastructure.models import CodeChange, Run


class SqlAlchemyPrDescriptionBadgeTargets:
    """The flag and the public-repository rule, in one short read. No GitHub call."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def for_run(self, run_id: UUID) -> PrDescriptionBadgeTarget | None:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(
                        ProviderInstallation.external_id,
                        Repository.full_name,
                        CodeChange.external_number,
                    )
                    .select_from(Run)
                    .join(CodeChange, CodeChange.id == Run.code_change_id)
                    .join(Repository, Repository.id == CodeChange.repository_id)
                    .join(
                        ProviderInstallation,
                        ProviderInstallation.id == Repository.provider_installation_id,
                    )
                    .where(
                        Run.id == run_id,
                        ProviderInstallation.provider == "github",
                        ProviderInstallation.deleted_at.is_(None),
                        Repository.installation_available.is_(True),
                        Repository.pr_description_badge.is_(True),
                        Repository.private.is_(False),
                        Repository.private_observed_at > func.now() - VISIBILITY_MAX_AGE,
                    )
                )
            ).one_or_none()
        if row is None:
            return None
        if not is_github_repository_full_name(row.full_name) or row.external_number < 1:
            return None
        return PrDescriptionBadgeTarget(
            int(row.external_id), row.full_name, int(row.external_number)
        )
