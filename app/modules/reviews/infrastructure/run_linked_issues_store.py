"""SQLAlchemy store for immutable per-run linked issue snapshots (#433 Part 1)."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.modules.reviews.application.linked_issues import LinkedIssueSnapshotItem
from app.modules.reviews.infrastructure.models import RunLinkedIssues


class SqlAlchemyRunLinkedIssuesStore:
    """Persist ``run_linked_issues`` once per run; first attempt always wins."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def load_linked_issues(self, run_id: UUID) -> tuple[LinkedIssueSnapshotItem, ...] | None:
        raw = await self._session.scalar(
            select(RunLinkedIssues.issues).where(RunLinkedIssues.run_id == run_id)
        )
        if raw is None:
            return None
        return tuple(LinkedIssueSnapshotItem.from_json(item) for item in raw)

    async def save_linked_issues(
        self, run_id: UUID, issues: tuple[LinkedIssueSnapshotItem, ...]
    ) -> tuple[LinkedIssueSnapshotItem, ...]:
        await self._session.execute(
            insert(RunLinkedIssues)
            .values(run_id=run_id, issues=[item.to_json() for item in issues])
            .on_conflict_do_nothing(index_elements=[RunLinkedIssues.run_id])
        )
        stored = await self.load_linked_issues(run_id)
        assert stored is not None
        return stored


class SqlAlchemyRunLinkedIssuesUnitOfWork(SqlAlchemyUnitOfWork):
    @property
    def linked_issues(self) -> SqlAlchemyRunLinkedIssuesStore:
        return SqlAlchemyRunLinkedIssuesStore(self.session)
