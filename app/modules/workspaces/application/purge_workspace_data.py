"""Purge and anonymize data of a deleted workspace (ADR 0003 §6, §6.1, #551)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from app.common.application.unit_of_work import UnitOfWork
from app.modules.workspaces.domain.status import WorkspaceStatus


class WorkspaceNotDeletedError(Exception):
    """Raised when attempting to purge a workspace that is not marked deleted."""


class WorkspaceHasActiveRunsError(Exception):
    """Raised when a deleted workspace still has non-terminal review runs."""

    def __init__(self, active_run_count: int) -> None:
        super().__init__(f"workspace still has {active_run_count} active run(s)")
        self.active_run_count = active_run_count


@dataclass(frozen=True)
class WorkspacePurgeState:
    id: UUID
    status: WorkspaceStatus
    data_purged_at: datetime | None


@dataclass(frozen=True)
class PurgeWorkspaceDataResult:
    workspace_id: UUID
    purged_at: datetime
    already_purged: bool = False
    repositories_count: int = 0
    runs_count: int = 0
    artifacts_deleted: int = 0
    rag_rows_deleted: int = 0
    access_rows_deleted: int = 0
    agent_flows_deleted: int = 0


class PurgeWorkspaceDataStore(Protocol):
    async def lock_workspace(self, workspace_id: UUID) -> WorkspacePurgeState | None: ...

    async def count_active_runs(self, workspace_id: UUID) -> int: ...

    async def purge_and_anonymize(
        self, workspace_id: UUID, *, now: datetime
    ) -> PurgeWorkspaceDataResult: ...


class PurgeWorkspaceDataUnitOfWork(UnitOfWork, Protocol):
    @property
    def store(self) -> PurgeWorkspaceDataStore: ...


class PurgeWorkspaceData:
    """Hard-delete code/RAG/access data and anonymize tombstone rows for a deleted workspace."""

    def __init__(
        self,
        uow_factory: Callable[[], PurgeWorkspaceDataUnitOfWork],
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._uow_factory = uow_factory
        self._clock = clock

    async def execute(self, workspace_id: UUID) -> PurgeWorkspaceDataResult | None:
        now = self._clock()
        async with self._uow_factory() as uow:
            state = await uow.store.lock_workspace(workspace_id)
            if state is None:
                return None
            if state.status is not WorkspaceStatus.DELETED:
                raise WorkspaceNotDeletedError(f"workspace {workspace_id} is {state.status.value}")
            if state.data_purged_at is not None:
                return PurgeWorkspaceDataResult(
                    workspace_id=workspace_id,
                    purged_at=state.data_purged_at,
                    already_purged=True,
                )
            active_runs = await uow.store.count_active_runs(workspace_id)
            if active_runs > 0:
                raise WorkspaceHasActiveRunsError(active_runs)
            result = await uow.store.purge_and_anonymize(workspace_id, now=now)
            await uow.commit()
            return result
