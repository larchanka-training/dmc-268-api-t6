"""SQLAlchemy implementation of ADR 0003 §6/§6.1 workspace data purge (#551)."""

from __future__ import annotations

from datetime import datetime
from hashlib import sha256
from typing import Any
from uuid import UUID

from sqlalchemy import String, cast, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.modules.auth.infrastructure.models import AuthAgentDeviceFlow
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
from app.modules.reviews.infrastructure.models import (
    CachedFileBlob,
    CodeChange,
    CodeChangeDiff,
    ContextManifest,
    ContextPayload,
    FinalReviewResult,
    Finding,
    ReviewCandidateCheckpoint,
    Run,
    RunAction,
    RunActionResponseBody,
    RunPolicyDocument,
    RunPolicySnapshot,
)
from app.modules.workspaces.application.purge_workspace_data import (
    PurgeWorkspaceDataResult,
    PurgeWorkspaceDataStore,
    PurgeWorkspaceDataUnitOfWork,
    WorkspacePurgeState,
)
from app.modules.workspaces.infrastructure.models import (
    GitHubInstallationAccessRevocation,
    GitHubUserRepositoryAccess,
    GitHubUserWorkspaceAccess,
    Workspace,
)

_EMPTY_RULES_SHA256 = sha256(b"[]").hexdigest()


def _rowcount(result: Any) -> int:
    return int(result.rowcount or 0)


async def _delete_by_column(
    session: AsyncSession, model: type[Any], column: Any, values: list[Any]
) -> int:
    if not values:
        return 0
    return _rowcount(await session.execute(delete(model).where(column.in_(values))))


async def _delete_access_rows(
    session: AsyncSession, workspace_id: UUID, installation_ids: list[UUID]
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
    return deleted


async def _delete_rag_index_rows(session: AsyncSession, repository_ids: list[UUID]) -> int:
    models = (
        CodeIndexEdge,
        CodeIndexImport,
        CodeIndexSymbol,
        CodeIndexFile,
        BitbucketPublishedManifest,
        BitbucketRawCheckpointBlob,
        BitbucketTreeCheckpointPage,
        CodeIndexState,
    )
    total = 0
    for model in models:
        total += await _delete_by_column(session, model, model.repository_id, repository_ids)
    return total


async def _delete_run_artifacts(
    session: AsyncSession, run_ids: list[UUID], repository_ids: list[UUID]
) -> int:
    run_models = (
        RunActionResponseBody,
        ReviewCandidateCheckpoint,
        ContextManifest,
        ContextPayload,
        RunPolicyDocument,
        RunPolicySnapshot,
        CodeChangeDiff,
    )
    total = 0
    for model in run_models:
        total += await _delete_by_column(session, model, model.run_id, run_ids)
    total += await _delete_by_column(
        session, CachedFileBlob, CachedFileBlob.repository_id, repository_ids
    )
    total += await _delete_by_column(
        session, RepositoryRulesStatus, RepositoryRulesStatus.repository_id, repository_ids
    )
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
        .values(
            name=func.concat("Deleted Workspace ", cast(Workspace.id, String)),
            data_purged_at=now,
        )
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
    if not repository_ids:
        return
    await _anonymize_repository_rows(session, repository_ids)


async def _anonymize_repository_rows(session: AsyncSession, repository_ids: list[UUID]) -> None:
    await session.execute(
        update(Repository)
        .where(Repository.id.in_(repository_ids))
        .values(
            full_name=func.concat("deleted-repo-", cast(Repository.id, String)),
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


async def _load_workspace_targets(
    session: AsyncSession, workspace_id: UUID
) -> tuple[list[UUID], list[UUID], list[str], list[UUID]]:
    installation_ids = list(
        await session.scalars(
            select(ProviderInstallation.id).where(ProviderInstallation.workspace_id == workspace_id)
        )
    )
    repo_rows = (
        list(
            (
                await session.execute(
                    select(Repository.id, Repository.full_name).where(
                        Repository.provider_installation_id.in_(installation_ids)
                    )
                )
            ).all()
        )
        if installation_ids
        else []
    )
    repository_ids = [row.id for row in repo_rows]
    full_names = [row.full_name for row in repo_rows]
    run_ids = (
        list(
            await session.scalars(
                select(Run.id)
                .join(CodeChange, CodeChange.id == Run.code_change_id)
                .where(CodeChange.repository_id.in_(repository_ids))
            )
        )
        if repository_ids
        else []
    )
    return installation_ids, repository_ids, full_names, run_ids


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

    async def purge_and_anonymize(
        self, workspace_id: UUID, *, now: datetime
    ) -> PurgeWorkspaceDataResult:
        installation_ids, repository_ids, full_names, run_ids = await _load_workspace_targets(
            self._session, workspace_id
        )
        agent_flows_deleted = await _delete_agent_flows(self._session, full_names)
        access_rows_deleted = await _delete_access_rows(
            self._session, workspace_id, installation_ids
        )
        rag_rows_deleted = await _delete_rag_index_rows(self._session, repository_ids)
        artifacts_deleted = await _delete_run_artifacts(self._session, run_ids, repository_ids)
        await _anonymize_workspace_entities(
            self._session, workspace_id, installation_ids, repository_ids, now
        )
        await _anonymize_run_entities(self._session, run_ids, now)
        return PurgeWorkspaceDataResult(
            workspace_id=workspace_id,
            purged_at=now,
            repositories_count=len(repository_ids),
            runs_count=len(run_ids),
            artifacts_deleted=artifacts_deleted,
            rag_rows_deleted=rag_rows_deleted,
            access_rows_deleted=access_rows_deleted,
            agent_flows_deleted=agent_flows_deleted,
        )


class SqlAlchemyPurgeWorkspaceDataUnitOfWork(SqlAlchemyUnitOfWork, PurgeWorkspaceDataUnitOfWork):
    @property
    def store(self) -> PurgeWorkspaceDataStore:
        return SqlAlchemyPurgeWorkspaceDataStore(self.session)
