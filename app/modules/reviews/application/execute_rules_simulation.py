"""Run a queued rules simulation in the worker (#311): claim, review, store the outcome.

A simulation has one attempt. A message delivered again finds it no longer ``queued`` and does
nothing: a second review would pay for the same calls twice, and a simulation left ``running``
by a dead worker is failed by its deadline when it is next read. The model is called outside
any transaction. Only the code of a failure is kept and logged: the text of an exception may
quote the pasted code, the rules or the provider's answer about them.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from app.common.application.unit_of_work import UnitOfWork
from app.modules.reviews.application.llm import LlmErrorCode
from app.modules.reviews.application.review_output import ReviewFinding, ReviewFindingV2
from app.modules.reviews.application.review_rules_simulation import SimulationReview
from app.modules.reviews.application.rules_simulation import (
    DEADLINE_EXCEEDED,
    SIMULATION_DEADLINE,
    RulesSimulation,
    RulesSimulationRequest,
    RulesSimulationStatus,
    SimulationFinding,
    SimulationStopReason,
)
from app.modules.reviews.application.run_failures import classify_failure

_LOGGER = logging.getLogger(__name__)
_INTERNAL_ERROR = "internal_error"


class SimulationReviewer(Protocol):
    async def execute(
        self, simulation: RulesSimulation, request: RulesSimulationRequest
    ) -> SimulationReview: ...


class SimulationJobStore(Protocol):
    """The simulation a message names, whoever its user is; flushes, never commits."""

    async def claim(
        self, simulation_id: UUID
    ) -> tuple[RulesSimulation, RulesSimulationRequest] | None:
        """Move a ``queued`` simulation to ``running``; ``None`` when it is not ``queued``."""
        ...

    async def succeed(
        self,
        simulation_id: UUID,
        findings: tuple[SimulationFinding, ...],
        stop_reason: SimulationStopReason | None,
        *,
        now: datetime,
    ) -> bool:
        """Finish a ``running`` simulation; ``False`` when it no longer is."""
        ...

    async def fail(self, simulation_id: UUID, error_code: str, *, now: datetime) -> bool:
        """Finish a ``running`` simulation; ``False`` when it no longer is."""
        ...


class SimulationJobUnitOfWork(UnitOfWork, Protocol):
    @property
    def simulations(self) -> SimulationJobStore: ...


class ExecuteRulesSimulation:
    def __init__(
        self,
        uow_factory: Callable[[], SimulationJobUnitOfWork],
        reviewer: SimulationReviewer,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._uow_factory = uow_factory
        self._reviewer = reviewer
        self._now = now

    async def execute(self, simulation_id: UUID) -> RulesSimulationStatus | None:
        """The status this call stored; ``None`` when the simulation was not its to finish."""
        async with self._uow_factory() as uow:
            claimed = await uow.simulations.claim(simulation_id)
            await uow.commit()
        if claimed is None:
            _LOGGER.info("Rules simulation %s is not queued; nothing to do", simulation_id)
            return None
        try:
            return await self._review(*claimed)
        except asyncio.CancelledError:
            # The worker stops. Failed now, the simulation frees its user at once instead of
            # at the deadline.
            try:
                await self._fail(simulation_id, _INTERNAL_ERROR, "CancelledError")
            except Exception as error:
                _LOGGER.error(
                    "Rules simulation %s stays running until its deadline: %s",
                    simulation_id,
                    type(error).__name__,
                )
            raise

    async def _review(
        self, simulation: RulesSimulation, request: RulesSimulationRequest
    ) -> RulesSimulationStatus | None:
        remaining = (simulation.created_at + SIMULATION_DEADLINE - self._now()).total_seconds()
        if remaining <= 0:
            return await self._fail(simulation.id, DEADLINE_EXCEEDED, "not started in time")
        try:
            async with asyncio.timeout(remaining) as deadline:
                review = await self._reviewer.execute(simulation, request)
        except Exception as error:
            code = DEADLINE_EXCEEDED if deadline.expired() else _failure_code(error)
            failure = code, type(error).__name__
        else:
            try:
                return await self._succeed(simulation.id, review)
            except Exception as error:
                # An answer PostgreSQL cannot hold, such as U+0000, must not read as "running".
                failure = _INTERNAL_ERROR, type(error).__name__
        # CONTRACT: outside ``except``. A database error raised there would carry the first
        # error in its chain, and the consumer logs the chain.
        return await self._fail(simulation.id, *failure)

    async def _succeed(
        self, simulation_id: UUID, review: SimulationReview
    ) -> RulesSimulationStatus | None:
        async with self._uow_factory() as uow:
            stored = await uow.simulations.succeed(
                simulation_id,
                tuple(_simulation_finding(finding) for finding in review.findings),
                review.stop_reason,
                now=self._now(),
            )
            await uow.commit()
        return RulesSimulationStatus.SUCCEEDED if stored else None

    async def _fail(
        self, simulation_id: UUID, error_code: str, cause: str
    ) -> RulesSimulationStatus | None:
        """``cause`` is the type of the error, never its text."""
        _LOGGER.warning("Rules simulation %s failed: %s (%s)", simulation_id, error_code, cause)
        async with self._uow_factory() as uow:
            stored = await uow.simulations.fail(simulation_id, error_code, now=self._now())
            await uow.commit()
        return RulesSimulationStatus.FAILED if stored else None


def _failure_code(error: Exception) -> str:
    code = classify_failure(error).error_code
    # The verifier had no time left before the same deadline; the caller knows one code of it.
    if code == LlmErrorCode.VERIFICATION_DEADLINE_EXCEEDED.value:
        return DEADLINE_EXCEEDED
    return code


def _simulation_finding(finding: ReviewFinding | ReviewFindingV2) -> SimulationFinding:
    return SimulationFinding(
        path=finding.path,
        line=finding.line,
        start_line=finding.start_line,
        severity=finding.severity,
        category=finding.category,
        title=finding.title,
        body=finding.body,
        suggestion=finding.suggestion,
        confidence=finding.confidence,
        rule_name=finding.rule_name,
    )
