"""SQLAlchemy implementation of ADR 0003 §6/§6.1 batched workspace data purge (#551)."""

from __future__ import annotations

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import String, case, cast, delete, func, literal_column, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.modules.auth.infrastructure.models import AuthAgentDeviceFlow, AuthAgentToken
from app.modules.code_index.infrastructure.models import (
    BitbucketPublishedManifest,
    BitbucketRawCheckpointBlob,
    BitbucketTreeCheckpointPage,
    CodeIndexEdge,
    CodeIndexFile,
    CodeIndexImport,
    CodeIndexState,
    CodeIndexSymbol,
)
from app.modules.repositories.infrastructure.models import (
    ProviderInstallation,
    RepoConventionDraft,
    RepoConventions,
    Repository,
    RepositoryRulesStatus,
    RuleVersion,
)
from app.modules.reviews.application.handle_review_run import TERMINAL_STATES
from app.modules.reviews.application.rules_simulation import RulesSimulationStatus
from app.modules.reviews.infrastructure.models import (
    CachedFileBlob,
    CodeChange,
    CodeChangeDiff,
    ContextManifest,
    ContextPayload,
    FinalReviewResult,
    Finding,
    ReviewCandidateCheckpoint,
    RulesSimulation,
    Run,
    RunAction,
    RunActionResponseBody,
    RunLinkedIssues,
    RunPolicyDocument,
    RunPolicySnapshot,
)
from app.modules.workspaces.application.purge_workspace_data import (
    PurgeWorkspaceDataStore,
    PurgeWorkspaceDataUnitOfWork,
    WorkspaceEntitiesPurgeStats,
    WorkspacePurgeState,
)
from app.modules.workspaces.infrastructure.models import (
    GitHubInstallationAccessRevocation,
    GitHubUserRepositoryAccess,
    GitHubUserWorkspaceAccess,
    Workspace,
)

# Reuse RuleVersion.from_rules so canonical JSON rules checksum stays single-sourced.
_EMPTY_RULES_SHA256 = RuleVersion.from_rules(
    repository_id=UUID(int=0), version=1, rules=[]
).checksum


def _rowcount(result: Any) -> int:
    return int(result.rowcount or 0)


async def _delete_by_column(
    session: AsyncSession, model: type[Any], column: Any, values: list[Any]
) -> int:
    if not values:
        return 0
    return _rowcount(await session.execute(delete(model).where(column.in_(values))))


async def _delete_access_rows(
    session: AsyncSession, workspace_id: UUID, installation_ids: list[UUID], now: datetime
) -> int:
    deleted = _rowcount(
        await session.execute(
            delete(GitHubUserWorkspaceAccess).where(
                GitHubUserWorkspaceAccess.workspace_id == workspace_id
            )
        )
    )
    deleted += await _delete_by_column(
        session,
        GitHubUserRepositoryAccess,
        GitHubUserRepositoryAccess.provider_installation_id,
        installation_ids,
    )
    deleted += await _delete_by_column(
        session,
        GitHubInstallationAccessRevocation,
        GitHubInstallationAccessRevocation.provider_installation_id,
        installation_ids,
    )
    await session.execute(
        update(AuthAgentToken)
        .where(AuthAgentToken.workspace_id == workspace_id)
        .values(revoked_at=func.coalesce(AuthAgentToken.revoked_at, now))
    )
    return deleted


async def _delete_rag_index_rows(session: AsyncSession, repository_ids: list[UUID]) -> int:
    # Delete CodeIndexState first: an active replace_file() holds FOR NO KEY UPDATE on it,
    # so waiting here lets in-flight writes commit before graph rows are wiped. The
    # bitbucket_* checkpoint/manifest tables cascade from code_index_states.
    if not repository_ids:
        return 0
    total = _rowcount(
        await session.execute(
            delete(CodeIndexState).where(CodeIndexState.repository_id.in_(repository_ids))
        )
    )
    for model in (
        CodeIndexEdge,
        CodeIndexImport,
        CodeIndexSymbol,
        CodeIndexFile,
        BitbucketPublishedManifest,
        BitbucketRawCheckpointBlob,
        BitbucketTreeCheckpointPage,
    ):
        total += await _delete_by_column(session, model, model.repository_id, repository_ids)
    return total


async def _delete_repo_artifacts(session: AsyncSession, repository_ids: list[UUID]) -> int:
    total = await _delete_by_column(
        session, CachedFileBlob, CachedFileBlob.repository_id, repository_ids
    )
    total += await _delete_by_column(
        session, RepositoryRulesStatus, RepositoryRulesStatus.repository_id, repository_ids
    )
    return total


async def _delete_run_artifacts(session: AsyncSession, run_ids: list[UUID]) -> int:
    total = 0
    for model in (
        RunActionResponseBody,
        ReviewCandidateCheckpoint,
        ContextManifest,
        ContextPayload,
        RunLinkedIssues,
        RunPolicyDocument,
        RunPolicySnapshot,
        CodeChangeDiff,
    ):
        total += await _delete_by_column(session, model, model.run_id, run_ids)
    return total


async def _delete_agent_flows(session: AsyncSession, full_names: list[str]) -> int:
    if not full_names:
        return 0
    lowered = [name.lower() for name in full_names]
    return _rowcount(
        await session.execute(
            delete(AuthAgentDeviceFlow).where(
                func.lower(AuthAgentDeviceFlow.repository).in_(lowered)
            )
        )
    )


async def _anonymize_workspace_entities(
    session: AsyncSession,
    workspace_id: UUID,
    installation_ids: list[UUID],
    repository_ids: list[UUID],
    now: datetime,
) -> None:
    await session.execute(
        update(Workspace)
        .where(Workspace.id == workspace_id)
        .values(name=func.concat("Deleted Workspace ", cast(Workspace.id, String)))
    )
    if installation_ids:
        await session.execute(
            update(ProviderInstallation)
            .where(ProviderInstallation.id.in_(installation_ids))
            .values(
                account_external_id=None,
                provider_metadata={},
                deleted_at=func.coalesce(ProviderInstallation.deleted_at, now),
            )
        )
    if repository_ids:
        await _anonymize_repository_rows(session, repository_ids, now)


async def _anonymize_repository_rows(
    session: AsyncSession, repository_ids: list[UUID], now: datetime
) -> None:
    await session.execute(
        update(Repository)
        .where(Repository.id.in_(repository_ids))
        .values(
            full_name=func.concat("deleted-repo-", cast(Repository.id, String)),
            default_branch="deleted",
            web_url=func.concat("https://deleted.local/", cast(Repository.id, String)),
        )
    )
    await session.execute(
        update(CodeChange)
        .where(CodeChange.repository_id.in_(repository_ids))
        .values(
            title="[DELETED]",
            description=None,
            author_login="deleted-user",
            source_branch="deleted",
            target_branch="deleted",
            web_url="https://redacted.local",
        )
    )
    await _anonymize_rules_simulations(session, repository_ids, now)
    await _anonymize_rules_and_conventions(session, repository_ids)


async def _anonymize_rules_simulations(
    session: AsyncSession, repository_ids: list[UUID], now: datetime
) -> None:
    # Stop queued/running simulations before wiping inputs so a late worker succeed() cannot
    # write client code quotes into findings after the workspace has already been purged.
    await session.execute(
        update(RulesSimulation)
        .where(
            RulesSimulation.repository_id.in_(repository_ids),
            RulesSimulation.status.in_(
                (RulesSimulationStatus.QUEUED, RulesSimulationStatus.RUNNING)
            ),
        )
        .values(
            status=RulesSimulationStatus.FAILED,
            error_code="workspace_deleted",
            finished_at=func.coalesce(RulesSimulation.finished_at, now),
        )
    )
    await session.execute(
        update(RulesSimulation)
        .where(RulesSimulation.repository_id.in_(repository_ids))
        .values(
            path="[DELETED]",
            content="",
            rules_md="",
            findings=case(
                (RulesSimulation.findings.is_not(None), literal_column("'[]'::jsonb")),
                else_=None,
            ),
            context=None,
        )
    )


async def _anonymize_rules_and_conventions(
    session: AsyncSession, repository_ids: list[UUID]
) -> None:
    await session.execute(
        update(RuleVersion)
        .where(RuleVersion.repository_id.in_(repository_ids))
        .values(rules=[], checksum=_EMPTY_RULES_SHA256)
    )
    convention_ids = select(RepoConventions.id).where(
        RepoConventions.repository_id.in_(repository_ids)
    )
    await session.execute(
        update(RepoConventionDraft)
        .where(RepoConventionDraft.repo_conventions_id.in_(convention_ids))
        .values(files=[])
    )
    await session.execute(
        update(RepoConventions)
        .where(RepoConventions.repository_id.in_(repository_ids))
        .values(key_patterns=[], recommendations=[], languages={}, agents_md="")
    )


async def _anonymize_run_entities(
    session: AsyncSession, run_ids: list[UUID], now: datetime
) -> None:
    if not run_ids:
        return
    await session.execute(
        update(Run)
        .where(Run.id.in_(run_ids))
        .values(
            base_ref=None,
            review_body=None,
            error_message=None,
            triggered_by="deleted-user",
            data_purged_at=func.coalesce(Run.data_purged_at, now),
            updated_at=Run.updated_at,
        )
    )
    await session.execute(
        update(RunAction)
        .where(RunAction.run_id.in_(run_ids))
        .values(request={}, response=None, response_ref=None)
    )
    await session.execute(
        update(Finding)
        .where(Finding.run_id.in_(run_ids))
        .values(
            title="[DELETED]",
            body="",
            suggestion=None,
            file_path="[DELETED]",
            rule_name=None,
            rule_link=None,
        )
    )
    await session.execute(
        update(FinalReviewResult)
        .where(FinalReviewResult.run_id.in_(run_ids))
        .values(result={}, publication_plan={})
    )


async def _load_workspace_repo_targets(
    session: AsyncSession, workspace_id: UUID
) -> tuple[list[UUID], list[UUID], list[str]]:
    installation_ids = list(
        await session.scalars(
            select(ProviderInstallation.id).where(ProviderInstallation.workspace_id == workspace_id)
        )
    )
    if not installation_ids:
        return [], [], []
    repo_rows = list(
        (
            await session.execute(
                select(Repository.id, Repository.full_name).where(
                    Repository.provider_installation_id.in_(installation_ids)
                )
            )
        ).all()
    )
    return installation_ids, [row.id for row in repo_rows], [row.full_name for row in repo_rows]


class SqlAlchemyPurgeWorkspaceDataStore(PurgeWorkspaceDataStore):
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_workspace(self, workspace_id: UUID) -> WorkspacePurgeState | None:
        row = (
            await self._session.execute(
                select(Workspace.id, Workspace.status, Workspace.data_purged_at)
                .where(Workspace.id == workspace_id)
                .with_for_update()
            )
        ).one_or_none()
        if row is None:
            return None
        return WorkspacePurgeState(id=row.id, status=row.status, data_purged_at=row.data_purged_at)

    async def count_active_runs(self, workspace_id: UUID) -> int:
        stmt = (
            select(func.count(Run.id))
            .join(CodeChange, CodeChange.id == Run.code_change_id)
            .join(Repository, Repository.id == CodeChange.repository_id)
            .join(
                ProviderInstallation,
                ProviderInstallation.id == Repository.provider_installation_id,
            )
            .where(
                ProviderInstallation.workspace_id == workspace_id,
                Run.state.notin_(TERMINAL_STATES),
            )
        )
        return int(await self._session.scalar(stmt) or 0)

    async def purge_workspace_entities(
        self, workspace_id: UUID, *, now: datetime
    ) -> WorkspaceEntitiesPurgeStats:
        installation_ids, repository_ids, full_names = await _load_workspace_repo_targets(
            self._session, workspace_id
        )
        agent_flows_deleted = await _delete_agent_flows(self._session, full_names)
        access_rows_deleted = await _delete_access_rows(
            self._session, workspace_id, installation_ids, now
        )
        rag_rows_deleted = await _delete_rag_index_rows(self._session, repository_ids)
        repo_artifacts_deleted = await _delete_repo_artifacts(self._session, repository_ids)
        await _anonymize_workspace_entities(
            self._session, workspace_id, installation_ids, repository_ids, now
        )
        return WorkspaceEntitiesPurgeStats(
            repositories_count=len(repository_ids),
            rag_rows_deleted=rag_rows_deleted,
            repo_artifacts_deleted=repo_artifacts_deleted,
            access_rows_deleted=access_rows_deleted,
            agent_flows_deleted=agent_flows_deleted,
        )

    async def purge_runs_batch(
        self,
        workspace_id: UUID,
        *,
        after_run_id: UUID | None,
        limit: int,
        now: datetime,
    ) -> tuple[list[UUID], int]:
        stmt = (
            select(Run.id)
            .join(CodeChange, CodeChange.id == Run.code_change_id)
            .join(Repository, Repository.id == CodeChange.repository_id)
            .join(
                ProviderInstallation,
                ProviderInstallation.id == Repository.provider_installation_id,
            )
            .where(ProviderInstallation.workspace_id == workspace_id)
            .order_by(Run.id)
            .limit(limit)
        )
        if after_run_id is not None:
            stmt = stmt.where(Run.id > after_run_id)
        run_ids = list(await self._session.scalars(stmt))
        if not run_ids:
            return [], 0
        artifacts_deleted = await _delete_run_artifacts(self._session, run_ids)
        await _anonymize_run_entities(self._session, run_ids, now)
        return run_ids, artifacts_deleted

    async def mark_workspace_purged(self, workspace_id: UUID, *, now: datetime) -> datetime:
        purged_at = await self._session.scalar(
            update(Workspace)
            .where(Workspace.id == workspace_id)
            .values(data_purged_at=func.coalesce(Workspace.data_purged_at, now))
            .returning(Workspace.data_purged_at)
        )
        assert purged_at is not None
        return purged_at


class SqlAlchemyPurgeWorkspaceDataUnitOfWork(SqlAlchemyUnitOfWork, PurgeWorkspaceDataUnitOfWork):
    @property
    def store(self) -> PurgeWorkspaceDataStore:
        return SqlAlchemyPurgeWorkspaceDataStore(self.session)
