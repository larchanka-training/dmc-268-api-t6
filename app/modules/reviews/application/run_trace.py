"""Run step records in ``run_actions`` (docs/PIPELINE_SPEC.md §2)."""

from __future__ import annotations

import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol
from uuid import UUID

from app.common.application.unit_of_work import UnitOfWork
from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.policy_errors import PolicyError


class RunTrace(Protocol):
    """Each call is its own short transaction, outside any provider call."""

    async def record(
        self,
        run_id: UUID,
        tool: str,
        request: dict[str, Any],
        response: Any,
        started_at: datetime,
        duration_ms: int,
    ) -> None: ...


class RunTraceStore(Protocol):
    """Repository side of the trace: adds rows and flushes, never commits."""

    async def add_action(
        self,
        run_id: UUID,
        tool: str,
        request: dict[str, Any],
        response: Any,
        started_at: datetime,
        duration_ms: int,
    ) -> None: ...

    async def save_context_payload(self, run_id: UUID, summary: dict[str, Any]) -> None: ...

    async def save_summary_only_stop(
        self,
        run_id: UUID,
        summarize: Callable[[list[DiffSnapshot]], dict[str, Any]],
    ) -> dict[str, Any]: ...

    async def save_without_text_payload(
        self,
        run_id: UUID,
        summarize: Callable[[list[DiffSnapshot]], dict[str, Any]],
    ) -> dict[str, Any]: ...


class RunTraceUnitOfWork(UnitOfWork, Protocol):
    @property
    def trace(self) -> RunTraceStore: ...


class TransactionalRunTrace:
    """``RunTrace`` and ``ContextPayloadStore``: each record commits in its own short UoW."""

    def __init__(self, uow_factory: Callable[[], RunTraceUnitOfWork]) -> None:
        self._uow_factory = uow_factory

    async def record(
        self,
        run_id: UUID,
        tool: str,
        request: dict[str, Any],
        response: Any,
        started_at: datetime,
        duration_ms: int,
    ) -> None:
        async with self._uow_factory() as uow:
            await uow.trace.add_action(run_id, tool, request, response, started_at, duration_ms)
            await uow.commit()

    async def save_context_payload(self, run_id: UUID, summary: dict[str, Any]) -> None:
        async with self._uow_factory() as uow:
            await uow.trace.save_context_payload(run_id, summary)
            await uow.commit()

    async def save_summary_only_stop(
        self,
        run_id: UUID,
        summarize: Callable[[list[DiffSnapshot]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Mark the stop's rows and store coverage of the reloaded rows, then commit."""
        async with self._uow_factory() as uow:
            summary = await uow.trace.save_summary_only_stop(run_id, summarize)
            await uow.commit()
        return summary

    async def save_without_text_payload(
        self,
        run_id: UUID,
        summarize: Callable[[list[DiffSnapshot]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Clear residual review patches and store no-text coverage in one commit."""
        async with self._uow_factory() as uow:
            summary = await uow.trace.save_without_text_payload(run_id, summarize)
            await uow.commit()
        return summary


REDACTED_STEP_ERROR_MESSAGE = "step failed (exception details withheld)"


@dataclass
class TracedStep:
    response: Any = None


def step_error_payload(exc: BaseException) -> dict[str, Any]:
    """Build a safe ``{type, message, ...}`` error dict for ``run_actions``.

    Unexpected exceptions never persist ``str(exc)`` because database or transport errors
    can embed DSNs, credentials, or SQL exposed via ``GET /api/runs/{id}/actions/...``.
    Domain ``PolicyError`` retains its structured ``diagnostic`` and message (RFS §9);
    expected ``RunFailure`` retains its own message and ``code``.
    """
    from app.modules.reviews.application.run_failures import RunFailure

    if isinstance(exc, PolicyError):
        return {
            "type": type(exc).__name__,
            "message": str(exc)[:1000],
            "diagnostic": exc.diagnostic(),
        }
    if isinstance(exc, RunFailure):
        return {
            "type": type(exc).__name__,
            "message": str(exc)[:1000],
            "code": exc.error_code,
        }
    return {"type": type(exc).__name__, "message": REDACTED_STEP_ERROR_MESSAGE}


@asynccontextmanager
async def traced_step(
    trace: RunTrace | None,
    run_id: UUID,
    tool: str,
    request: dict[str, Any],
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> AsyncIterator[TracedStep]:
    """Record the step with its duration; a failed step stores ``{error: {...}}`` and re-raises."""
    step = TracedStep()
    started_at = now()
    started = time.monotonic()
    try:
        yield step
    except BaseException as exc:
        if trace is not None:
            await trace.record(
                run_id,
                tool,
                request,
                {"error": step_error_payload(exc)},
                started_at,
                int((time.monotonic() - started) * 1000),
            )
        raise
    if trace is not None:
        await trace.record(
            run_id,
            tool,
            request,
            step.response,
            started_at,
            int((time.monotonic() - started) * 1000),
        )


class ContextPayloadStore(Protocol):
    async def save_context_payload(self, run_id: UUID, summary: dict[str, Any]) -> None: ...

    async def save_summary_only_stop(
        self,
        run_id: UUID,
        summarize: Callable[[list[DiffSnapshot]], dict[str, Any]],
    ) -> dict[str, Any]: ...

    async def save_without_text_payload(
        self,
        run_id: UUID,
        summarize: Callable[[list[DiffSnapshot]], dict[str, Any]],
    ) -> dict[str, Any]: ...


class ContextTrace(RunTrace, ContextPayloadStore, Protocol):
    """The trace of an attempt that also keeps its ``context_payloads`` row (the stage's)."""
