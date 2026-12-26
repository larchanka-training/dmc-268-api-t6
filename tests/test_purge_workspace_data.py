"""Unit tests for the deleted-workspace data purge use case (#551, ADR 0003 §6)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import TracebackType
from uuid import UUID, uuid4

import pytest

from app.modules.workspaces.application.purge_workspace_data import (
    PurgeWorkspaceData,
    PurgeWorkspaceDataResult,
    PurgeWorkspaceDataStore,
    WorkspaceHasActiveRunsError,
    WorkspaceNotDeletedError,
    WorkspacePurgeState,
)
from app.modules.workspaces.domain.status import WorkspaceStatus

_NOW = datetime(2026, 12, 26, 16, 0, tzinfo=UTC)


class _FakeStore(PurgeWorkspaceDataStore):
    def __init__(self, state: WorkspacePurgeState | None, *, active_runs: int = 0) -> None:
        self._state = state
        self._active_runs = active_runs
        self.purged_ids: list[UUID] = []

    async def lock_workspace(self, workspace_id: UUID) -> WorkspacePurgeState | None:
        return self._state

    async def count_active_runs(self, workspace_id: UUID) -> int:
        return self._active_runs

    async def purge_and_anonymize(
        self, workspace_id: UUID, *, now: datetime
    ) -> PurgeWorkspaceDataResult:
        self.purged_ids.append(workspace_id)
        return PurgeWorkspaceDataResult(
            workspace_id=workspace_id,
            purged_at=now,
            repositories_count=1,
            runs_count=2,
            artifacts_deleted=5,
            rag_rows_deleted=3,
            access_rows_deleted=2,
            agent_flows_deleted=1,
        )


class _FakeUoW:
    def __init__(self, store: _FakeStore) -> None:
        self.store = store
        self.committed = False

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
        self.committed = True

    async def rollback(self) -> None:
        return None


def _run(
    state: WorkspacePurgeState | None, *, active_runs: int = 0
) -> tuple[PurgeWorkspaceDataResult | None, _FakeStore, _FakeUoW]:
    ws_id = state.id if state is not None else uuid4()
    store = _FakeStore(state, active_runs=active_runs)
    uow = _FakeUoW(store)
    result = asyncio.run(PurgeWorkspaceData(lambda: uow, clock=lambda: _NOW).execute(ws_id))
    return result, store, uow


def test_missing_workspace_returns_none() -> None:
    result, store, uow = _run(None)
    assert result is None
    assert store.purged_ids == []
    assert not uow.committed


def test_active_workspace_is_rejected() -> None:
    ws_id = uuid4()
    with pytest.raises(WorkspaceNotDeletedError):
        _run(WorkspacePurgeState(id=ws_id, status=WorkspaceStatus.ACTIVE, data_purged_at=None))


def test_already_purged_workspace_is_idempotent() -> None:
    ws_id = uuid4()
    earlier = datetime(2026, 12, 20, 10, 0, tzinfo=UTC)
    result, store, uow = _run(
        WorkspacePurgeState(id=ws_id, status=WorkspaceStatus.DELETED, data_purged_at=earlier)
    )
    assert result == PurgeWorkspaceDataResult(
        workspace_id=ws_id, purged_at=earlier, already_purged=True
    )
    assert store.purged_ids == []
    assert not uow.committed


def test_deleted_workspace_with_active_runs_is_refused() -> None:
    ws_id = uuid4()
    with pytest.raises(WorkspaceHasActiveRunsError) as exc_info:
        _run(
            WorkspacePurgeState(id=ws_id, status=WorkspaceStatus.DELETED, data_purged_at=None),
            active_runs=2,
        )
    assert exc_info.value.active_run_count == 2


def test_deleted_workspace_with_terminal_runs_purges_and_commits() -> None:
    ws_id = uuid4()
    result, store, uow = _run(
        WorkspacePurgeState(id=ws_id, status=WorkspaceStatus.DELETED, data_purged_at=None),
        active_runs=0,
    )
    assert result == PurgeWorkspaceDataResult(
        workspace_id=ws_id,
        purged_at=_NOW,
        repositories_count=1,
        runs_count=2,
        artifacts_deleted=5,
        rag_rows_deleted=3,
        access_rows_deleted=2,
        agent_flows_deleted=1,
    )
    assert store.purged_ids == [ws_id]
    assert uow.committed
