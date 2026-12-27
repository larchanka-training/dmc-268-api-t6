"""PostgreSQL adapter of the worker for rules simulations (#311).

The message names the simulation, so there is no user and no ``AuthScope`` here. The portal reads
and creates simulations through ``rules_simulation_store``, which needs one.
"""

from __future__ import annotations

from dataclasses import asdict
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.common.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.modules.reviews.application.review_rules_simulation import SimulationReview
from app.modules.reviews.application.rules_simulation import (
    RulesSimulation,
    RulesSimulationRequest,
    RulesSimulationStatus,
)
from app.modules.reviews.infrastructure.models import RulesSimulation as RulesSimulationRow
from app.modules.reviews.infrastructure.rules_simulation_store import RulesSimulationStoreError


class SqlAlchemySimulationJobStore:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def claim(
        self, simulation_id: UUID
    ) -> tuple[RulesSimulation, RulesSimulationRequest] | None:
        row = (
            await self._session.execute(
                update(RulesSimulationRow)
                .where(
                    RulesSimulationRow.id == simulation_id,
                    RulesSimulationRow.status == RulesSimulationStatus.QUEUED,
                )
                .values(status=RulesSimulationStatus.RUNNING)
                .returning(
                    RulesSimulationRow.repository_id,
                    RulesSimulationRow.mode,
                    RulesSimulationRow.path,
                    RulesSimulationRow.content,
                    RulesSimulationRow.rules_md,
                    RulesSimulationRow.created_at,
                )
                .execution_options(synchronize_session=False)
            )
        ).one_or_none()
        if row is None:
            return None
        simulation = RulesSimulation(
            id=simulation_id,
            repository_id=row.repository_id,
            mode=row.mode,
            path=row.path,
            status=RulesSimulationStatus.RUNNING,
            error_code=None,
            created_at=row.created_at,
            finished_at=None,
        )
        request = RulesSimulationRequest(
            repository_id=row.repository_id,
            mode=row.mode,
            path=row.path,
            content=row.content,
            rules_md=row.rules_md,
        )
        return simulation, request

    async def succeed(
        self,
        simulation_id: UUID,
        review: SimulationReview,
        *,
        now: datetime,
    ) -> bool:
        try:
            return await self._finish(
                simulation_id,
                status=RulesSimulationStatus.SUCCEEDED,
                findings=[asdict(finding) for finding in review.findings],
                stop_reason=review.stop_reason,
                context=None if review.context is None else asdict(review.context),
                finished_at=now,
            )
        except DBAPIError:
            # ``from None``: a driver error may quote the findings, and they quote the code.
            raise RulesSimulationStoreError("storing the result of a simulation failed") from None

    async def fail(self, simulation_id: UUID, error_code: str, *, now: datetime) -> bool:
        return await self._finish(
            simulation_id,
            status=RulesSimulationStatus.FAILED,
            error_code=error_code,
            finished_at=now,
        )

    async def _finish(self, simulation_id: UUID, **values: Any) -> bool:
        finished = await self._session.scalar(
            update(RulesSimulationRow)
            .where(
                RulesSimulationRow.id == simulation_id,
                RulesSimulationRow.status == RulesSimulationStatus.RUNNING,
            )
            .values(**values)
            .returning(RulesSimulationRow.id)
            .execution_options(synchronize_session=False)
        )
        return finished is not None


class SqlAlchemySimulationJobUnitOfWork(SqlAlchemyUnitOfWork):
    @property
    def simulations(self) -> SqlAlchemySimulationJobStore:
        return SqlAlchemySimulationJobStore(self.session)
