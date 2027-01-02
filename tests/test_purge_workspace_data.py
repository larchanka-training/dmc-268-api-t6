"""Unit tests and metadata coverage guard for deleted-workspace data purge (#551, ADR 0003)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import TracebackType
from uuid import UUID, uuid4

import pytest

from app.bootstrap.db_metadata import metadata
from app.modules.workspaces.application.purge_workspace_data import (
    PurgeWorkspaceData,
    PurgeWorkspaceDataResult,
    PurgeWorkspaceDataStore,
    WorkspaceEntitiesPurgeStats,
    WorkspaceHasActiveRunsError,
    WorkspaceNotDeletedError,
    WorkspacePurgeState,
)
from app.modules.workspaces.domain.status import WorkspaceStatus

_NOW = datetime(2026, 12, 26, 16, 0, tzinfo=UTC)

# Every SQLAlchemy metadata table must have an explicit ADR 0003 §6 disposition so newly added
# tables cannot silently leak client data after workspace deletion (#551).
_DELETED_TABLES = frozenset(
    {
        "auth_agent_device_flows",
        "bitbucket_published_manifests",
        "bitbucket_raw_checkpoint_blobs",
        "bitbucket_tree_checkpoint_pages",
        "cached_file_blobs",
        "code_change_diffs",
        "code_index_edges",
        "code_index_files",
        "code_index_imports",
        "code_index_states",
        "code_index_symbols",
        "context_manifests",
        "context_payloads",
        "github_installation_access_revocations",
        "github_user_repository_access",
        "github_user_workspace_access",
        "repository_rules_status",
        "review_candidate_checkpoints",
        "run_action_responses",
        "run_linked_issues",
        "run_policy_documents",
        "run_policy_snapshots",
    }
)
_ANONYMIZED_OR_REVOKED_TABLES = frozenset(
    {
        "auth_agent_tokens",
        "code_changes",
        "final_review_results",
        "findings",
        "provider_installations",
        "repo_convention_drafts",
        "repo_conventions",
        "repositories",
        "rule_versions",
        "rules_simulations",
        "run_actions",
        "runs",
        "workspaces",
    }
)
_PRESERVED_TABLES = frozenset(
    {
        # Global user / auth / prompt tables (no workspace scope or client code).
        "auth_refresh_families",
        "auth_refresh_sessions",
        "github_user_installation_sync",
        "github_user_profiles",
        "prompt_versions",
        # Financial/audit tables retained per ADR 0003 §6.
        "balance_hold_allocations",
        "balance_holds",
        "comments",
        "credit_ledger",
        "payments",
        "usage_events",
        "withdrawal_attempts",
        # Webhook receipts retained 30 days by webhook-worker (ADR 0003 §6).
        "bitbucket_push_retry_candidates",
        "github_installation_removal_effects",
        "webhook_events",
        # Provider connection/binding tables revoked outside DB tx by worker / #496 (#551 P2+).
        "bitbucket_connections",
        "bitbucket_installation_identities",
        "bitbucket_publication_claims",
        "bitbucket_repository_identities",
        "bitbucket_repository_webhook_secrets",
        "bitbucket_run_origins",
        "bitbucket_status_publications",
        "gitlab_connections",
        "gitlab_project_bindings",
    }
)


class _FakeStore(PurgeWorkspaceDataStore):
    def __init__(
        self,
        state: WorkspacePurgeState | None,
        *,
        active_runs: int = 0,
        run_ids: list[UUID] | None = None,
    ) -> None:
        self._state = state
        self._active_runs = active_runs
        self._run_ids = list(run_ids or [])
        self.purged_entities: list[UUID] = []
        self.batch_calls: list[tuple[UUID | None, int]] = []
        self.marked_purged: list[UUID] = []

    async def lock_workspace(self, workspace_id: UUID) -> WorkspacePurgeState | None:
        return self._state

    async def count_active_runs(self, workspace_id: UUID) -> int:
        return self._active_runs

    async def purge_workspace_entities(
        self, workspace_id: UUID, *, now: datetime
    ) -> WorkspaceEntitiesPurgeStats:
        self.purged_entities.append(workspace_id)
        return WorkspaceEntitiesPurgeStats(
            repositories_count=1,
            rag_rows_deleted=3,
            repo_artifacts_deleted=2,
            access_rows_deleted=2,
            agent_flows_deleted=1,
        )

    async def purge_runs_batch(
        self,
        workspace_id: UUID,
        *,
        after_run_id: UUID | None,
        limit: int,
        now: datetime,
    ) -> tuple[list[UUID], int]:
        self.batch_calls.append((after_run_id, limit))
        remaining = [r for r in self._run_ids if after_run_id is None or r > after_run_id]
        batch = remaining[:limit]
        return batch, len(batch) * 2

    async def mark_workspace_purged(self, workspace_id: UUID, *, now: datetime) -> datetime:
        self.marked_purged.append(workspace_id)
        return now


class _FakeUoW:
    def __init__(self, store: _FakeStore, commits: list[str]) -> None:
        self.store = store
        self._commits = commits

    async def __aenter__(self) -> _FakeUoW:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        self._commits.append("commit")

    async def rollback(self) -> None:
        return None


def _run(
    state: WorkspacePurgeState | None,
    *,
    active_runs: int = 0,
    run_ids: list[UUID] | None = None,
    batch_size: int = 500,
) -> tuple[PurgeWorkspaceDataResult | None, _FakeStore, list[str]]:
    ws_id = state.id if state is not None else uuid4()
    store = _FakeStore(state, active_runs=active_runs, run_ids=run_ids)
    commits: list[str] = []
    use_case = PurgeWorkspaceData(
        lambda: _FakeUoW(store, commits),
        clock=lambda: _NOW,
        batch_size=batch_size,
    )
    result = asyncio.run(use_case.execute(ws_id))
    return result, store, commits


def test_every_metadata_table_has_explicit_purge_disposition() -> None:
    classified = _DELETED_TABLES | _ANONYMIZED_OR_REVOKED_TABLES | _PRESERVED_TABLES
    assert _DELETED_TABLES.isdisjoint(_ANONYMIZED_OR_REVOKED_TABLES)
    assert _DELETED_TABLES.isdisjoint(_PRESERVED_TABLES)
    assert _ANONYMIZED_OR_REVOKED_TABLES.isdisjoint(_PRESERVED_TABLES)
    assert set(metadata.tables) == classified


def test_missing_workspace_returns_none() -> None:
    result, store, commits = _run(None)
    assert result is None
    assert store.purged_entities == []
    assert commits == []


def test_active_workspace_is_rejected() -> None:
    ws_id = uuid4()
    with pytest.raises(WorkspaceNotDeletedError):
        _run(WorkspacePurgeState(id=ws_id, status=WorkspaceStatus.ACTIVE, data_purged_at=None))


def test_already_purged_workspace_is_idempotent() -> None:
    ws_id = uuid4()
    earlier = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    result, store, commits = _run(
        WorkspacePurgeState(id=ws_id, status=WorkspaceStatus.DELETED, data_purged_at=earlier)
    )
    assert result == PurgeWorkspaceDataResult(
        workspace_id=ws_id, purged_at=earlier, already_purged=True
    )
    assert store.purged_entities == []
    assert commits == []


def test_deleted_workspace_with_active_runs_is_refused() -> None:
    ws_id = uuid4()
    with pytest.raises(WorkspaceHasActiveRunsError) as exc_info:
        _run(
            WorkspacePurgeState(id=ws_id, status=WorkspaceStatus.DELETED, data_purged_at=None),
            active_runs=2,
        )
    assert exc_info.value.active_run_count == 2


def test_non_positive_batch_size_is_rejected() -> None:
    with pytest.raises(ValueError, match="batch_size"):
        PurgeWorkspaceData(lambda: _FakeUoW(_FakeStore(None), []), batch_size=0)


def test_deleted_workspace_purges_runs_in_committed_batches() -> None:
    ws_id = uuid4()
    run_ids = sorted([uuid4(), uuid4(), uuid4()])
    result, store, commits = _run(
        WorkspacePurgeState(id=ws_id, status=WorkspaceStatus.DELETED, data_purged_at=None),
        run_ids=run_ids,
        batch_size=2,
    )
    assert result == PurgeWorkspaceDataResult(
        workspace_id=ws_id,
        purged_at=_NOW,
        repositories_count=1,
        runs_count=3,
        artifacts_deleted=8,
        rag_rows_deleted=3,
        access_rows_deleted=2,
        agent_flows_deleted=1,
    )
    assert store.purged_entities == [ws_id]
    assert store.batch_calls == [(None, 2), (run_ids[1], 2)]
    assert store.marked_purged == [ws_id]
    # 1 entities commit + 2 batch commits + 1 final mark commit.
    assert len(commits) == 4
