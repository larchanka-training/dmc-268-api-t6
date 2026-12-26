"""The versions a rules simulation pins (#311), read as a new run of the repository gets them."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import Select, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.modules.repositories.infrastructure.models import (
    ProviderInstallation,
    Repository,
    RuleVersion,
)
from app.modules.reviews.application.policy_snapshot import PromptBindings
from app.modules.reviews.application.prompt_builder import review_rule_from_stored
from app.modules.reviews.application.review_path import REVIEW_SYSTEM_KEY
from app.modules.reviews.application.review_rules_simulation import SimulationPins
from app.modules.reviews.infrastructure.models import PromptVersion


class SqlAlchemySimulationPinsSource:
    """One short read in its own session. The ``POST`` has checked who sees the repository."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._session_factory = session_factory

    async def load(self, repository_id: UUID) -> SimulationPins | None:
        async with self._session_factory() as session:
            row = (await session.execute(_active_versions(repository_id))).one_or_none()
        if row is None:
            return None
        workspace_id, provider, rules, review, conventions, verifier = row
        return SimulationPins(
            workspace_id=workspace_id,
            provider=provider,
            system=review.content,
            rules=tuple(review_rule_from_stored(item) for item in rules.rules),
            service_defaults_rule_version_id=rules.id,
            defaults_checksum=rules.checksum,
            prompt_bindings=PromptBindings(
                review_system_checksum=review.checksum,
                review_system_key=review.key,
                review_system_version=f"v{review.version}",
                review_system_id=review.id,
                conventions_checksum=conventions.checksum,
                conventions_version=f"v{conventions.version}",
                conventions_id=conventions.id,
                verifier_checksum=verifier.checksum,
                verifier_version=f"v{verifier.version}",
                verifier_id=verifier.id,
            ),
        )


def _active_versions(
    repository_id: UUID,
) -> Select[tuple[UUID, str, RuleVersion, PromptVersion, PromptVersion, PromptVersion]]:
    """The active rules and prompts; no row when one of them is missing."""
    review, conventions, verifier = (aliased(PromptVersion) for _ in range(3))
    active_review = and_(review.key == REVIEW_SYSTEM_KEY, review.is_active.is_(True))
    return (
        select(
            ProviderInstallation.workspace_id,
            ProviderInstallation.provider,
            RuleVersion,
            review,
            conventions,
            verifier,
        )
        .select_from(Repository)
        .join(ProviderInstallation, ProviderInstallation.id == Repository.provider_installation_id)
        .join(
            RuleVersion,
            and_(RuleVersion.repository_id == Repository.id, RuleVersion.is_active.is_(True)),
        )
        .join(
            review,
            # The repository's own choice of the review prompt wins over the active one.
            or_(
                review.id == Repository.prompt_version_id,
                and_(Repository.prompt_version_id.is_(None), active_review),
            ),
        )
        .join(
            conventions,
            and_(conventions.key == "review.conventions", conventions.is_active.is_(True)),
        )
        .join(verifier, and_(verifier.key == "review.verifier", verifier.is_active.is_(True)))
        .where(Repository.id == repository_id)
    )
