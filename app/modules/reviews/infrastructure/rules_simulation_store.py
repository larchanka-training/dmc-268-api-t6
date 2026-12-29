"""PostgreSQL adapter of rules playground simulations (#311), scoped by the portal claim."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import Row, ScalarSelect, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import InstrumentedAttribute

from app.common.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.modules.analytics.infrastructure.models import UsageEvent
from app.modules.auth.application.scope import AuthScope
from app.modules.repositories.infrastructure.models import ProviderInstallation, Repository
from app.modules.reviews.application.rules_simulation import (
    ACTIVE_SIMULATION_STATUSES,
    DEADLINE_EXCEEDED,
    RulesSimulation,
    RulesSimulationRequest,
    RulesSimulationStatus,
    SimulationContext,
    SimulationFinding,
    SimulationUsage,
    SimulationWindow,
)
from app.modules.reviews.infrastructure.models import RulesSimulation as RulesSimulationRow
from app.modules.workspaces.infrastructure.models import Workspace
from app.modules.workspaces.infrastructure.repository_access import repository_access_predicate

# The predicate of ``uq_rules_simulations_one_active_per_user``, as ON CONFLICT infers it.
_ACTIVE_INDEX_WHERE = text("status IN ('queued', 'running')")
# A field a stored finding does not have yet takes its default.
_FINDINGS = TypeAdapter(tuple[SimulationFinding, ...])
_CONTEXT = TypeAdapter(SimulationContext)


def _spent(column: InstrumentedAttribute[Any]) -> ScalarSelect[Any]:
    """The sum of ``column`` over the calls of the simulation in the outer query."""
    return (
        select(func.coalesce(func.sum(column), 0))
        .where(UsageEvent.rules_simulation_id == RulesSimulationRow.id)
        .correlate(RulesSimulationRow)
        .scalar_subquery()
    )


class RulesSimulationStoreError(RuntimeError):
    """A database failure while storing a simulation, raised without the statement's values.

    A driver error quotes its parameters, and they hold the pasted code and rules.
    """


class SqlAlchemyRulesSimulationStore:
    def __init__(self, session: AsyncSession, scope: AuthScope | None) -> None:
        if scope is None:
            raise ValueError("SqlAlchemyRulesSimulationStore requires an AuthScope")
        self._session = session
        self._scope = scope

    async def repository_visible(self, repository_id: UUID) -> bool:
        found = await self._session.scalar(
            select(Repository.id).where(
                Repository.id == repository_id, repository_access_predicate(self._scope)
            )
        )
        return found is not None

    async def daily_budget(
        self, repository_id: UUID, *, now: datetime
    ) -> tuple[Decimal, Decimal] | None:
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        spent_today = (
            select(func.coalesce(func.sum(UsageEvent.cost_usd), 0))
            .where(UsageEvent.workspace_id == Workspace.id, UsageEvent.created_at >= day_start)
            .correlate(Workspace)
            .scalar_subquery()
        )
        row = (
            await self._session.execute(  # skylos: ignore[SKY-D211] select(), no SQL string
                select(Workspace.daily_budget_usd, spent_today)
                .join(ProviderInstallation, ProviderInstallation.workspace_id == Workspace.id)
                .join(Repository, Repository.provider_installation_id == ProviderInstallation.id)
                .where(Repository.id == repository_id, repository_access_predicate(self._scope))
            )
        ).one_or_none()
        if row is None:
            return None
        budget, spent = row
        return Decimal(budget), Decimal(spent)

    async def created_since(
        self, repository_id: UUID, since: datetime
    ) -> tuple[SimulationWindow, SimulationWindow]:
        # A statement of its own: the count must see what the lock waited for.
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('simulation_rate:' || :repository_id))"),
            {"repository_id": str(repository_id)},
        )
        created = RulesSimulationRow.created_at
        by_user = RulesSimulationRow.github_user_id == self._scope.user_id
        in_repository = RulesSimulationRow.repository_id == repository_id
        row = (
            await self._session.execute(
                select(
                    func.count().filter(by_user).label("user_count"),
                    func.min(created).filter(by_user).label("user_oldest"),
                    func.count().filter(in_repository).label("repository_count"),
                    func.min(created).filter(in_repository).label("repository_oldest"),
                ).where(created > since, or_(by_user, in_repository))
            )
        ).one()
        return (
            SimulationWindow(row.user_count, row.user_oldest),
            SimulationWindow(row.repository_count, row.repository_oldest),
        )

    async def expire_overdue(self, *, cutoff: datetime, now: datetime) -> None:
        await self._session.execute(
            update(RulesSimulationRow)
            .where(
                RulesSimulationRow.github_user_id == self._scope.user_id,
                RulesSimulationRow.status.in_(ACTIVE_SIMULATION_STATUSES),
                RulesSimulationRow.created_at <= cutoff,
            )
            .values(
                status=RulesSimulationStatus.FAILED,
                error_code=DEADLINE_EXCEEDED,
                finished_at=now,
            )
            .execution_options(synchronize_session=False)
        )

    async def create(
        self, simulation_id: UUID, request: RulesSimulationRequest, *, created_at: datetime
    ) -> RulesSimulation | None:
        statement = (
            insert(RulesSimulationRow)
            .values(
                id=simulation_id,
                repository_id=request.repository_id,
                github_user_id=self._scope.user_id,
                mode=request.mode,
                path=request.path,
                content=request.content,
                rules_md=request.rules_md,
                status=RulesSimulationStatus.QUEUED,
                created_at=created_at,
            )
            .on_conflict_do_nothing(
                index_elements=[RulesSimulationRow.github_user_id],
                index_where=_ACTIVE_INDEX_WHERE,
            )
            .returning(RulesSimulationRow.id)
        )
        try:
            inserted = await self._session.scalar(statement)
        except DBAPIError:
            raise RulesSimulationStoreError("storing the rules simulation failed") from None
        if inserted is None:
            return None
        return RulesSimulation(
            id=simulation_id,
            repository_id=request.repository_id,
            mode=request.mode,
            path=request.path,
            status=RulesSimulationStatus.QUEUED,
            error_code=None,
            created_at=created_at,
            finished_at=None,
        )

    async def fail_queued(self, simulation_id: UUID, error_code: str, *, now: datetime) -> None:
        await self._session.execute(
            update(RulesSimulationRow)
            .where(
                RulesSimulationRow.id == simulation_id,
                RulesSimulationRow.github_user_id == self._scope.user_id,
                RulesSimulationRow.status == RulesSimulationStatus.QUEUED,
            )
            .values(
                status=RulesSimulationStatus.FAILED,
                error_code=error_code,
                finished_at=now,
            )
            .execution_options(synchronize_session=False)
        )

    async def active_id(self) -> UUID | None:
        active: UUID | None = await self._session.scalar(
            select(RulesSimulationRow.id).where(
                RulesSimulationRow.github_user_id == self._scope.user_id,
                RulesSimulationRow.status.in_(ACTIVE_SIMULATION_STATUSES),
            )
        )
        return active

    async def get(self, simulation_id: UUID) -> RulesSimulation | None:
        # Columns only: the stored code and rules are never read back here.
        row = (
            await self._session.execute(
                select(
                    RulesSimulationRow.id,
                    RulesSimulationRow.repository_id,
                    RulesSimulationRow.mode,
                    RulesSimulationRow.path,
                    RulesSimulationRow.status,
                    RulesSimulationRow.error_code,
                    RulesSimulationRow.created_at,
                    RulesSimulationRow.finished_at,
                    RulesSimulationRow.findings,
                    RulesSimulationRow.stop_reason,
                    RulesSimulationRow.context,
                    _spent(UsageEvent.tokens_in).label("tokens_in"),
                    _spent(UsageEvent.tokens_out).label("tokens_out"),
                    _spent(UsageEvent.cost_usd).label("cost_usd"),
                )
                .join(Repository, Repository.id == RulesSimulationRow.repository_id)
                .where(
                    RulesSimulationRow.id == simulation_id,
                    RulesSimulationRow.github_user_id == self._scope.user_id,
                    repository_access_predicate(self._scope),
                )
            )
        ).one_or_none()
        return None if row is None else _simulation(row)


def _simulation(row: Row[Any]) -> RulesSimulation:
    return RulesSimulation(
        id=row.id,
        repository_id=row.repository_id,
        mode=row.mode,
        path=row.path,
        status=row.status,
        error_code=row.error_code,
        created_at=row.created_at,
        finished_at=row.finished_at,
        findings=None if row.findings is None else _FINDINGS.validate_python(row.findings),
        stop_reason=row.stop_reason,
        context=None if row.context is None else _CONTEXT.validate_python(row.context),
        usage=SimulationUsage(
            tokens_in=int(row.tokens_in),
            tokens_out=int(row.tokens_out),
            cost_usd=Decimal(row.cost_usd),
        ),
    )


class SqlAlchemyRulesSimulationUnitOfWork(SqlAlchemyUnitOfWork):
    def __init__(
        self, session_factory: async_sessionmaker[AsyncSession], scope: AuthScope | None
    ) -> None:
        if scope is None:
            raise ValueError("SqlAlchemyRulesSimulationUnitOfWork requires an AuthScope")
        super().__init__(session_factory)
        self._scope = scope

    @property
    def simulations(self) -> SqlAlchemyRulesSimulationStore:
        return SqlAlchemyRulesSimulationStore(self.session, self._scope)
