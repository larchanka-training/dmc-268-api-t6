"""``llm.call`` run actions (docs/PIPELINE_SPEC.md §2) behind the ``LlmCallTrace`` port."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from app.modules.reviews.application.llm import (
    LLM_RESULT_CACHE_TOOL,
    LlmCallRecord,
    result_cache_hit_request,
)
from app.modules.reviews.application.run_trace import RunTrace

LLM_CALL_TOOL = "llm.call"


class RunTraceLlmCalls:
    """Write each provider call through the shared ``RunTrace`` of the worker.

    ``SqlAlchemyRunTraceStore.add_action`` locks the Run row for the next index and
    stores a response over 64 KB in ``run_action_responses``; every write is its own
    short transaction after the call returned or failed.
    """

    def __init__(self, trace: RunTrace) -> None:
        self._trace = trace

    async def record_call(self, run_id: UUID, record: LlmCallRecord) -> None:
        await self._trace.record(
            run_id,
            LLM_CALL_TOOL,
            record.request_json(),
            record.response_json(),
            record.started_at,
            record.duration_ms,
        )

    async def record_result_cache_hit(
        self,
        run_id: UUID,
        operation: str,
        *,
        started_at: datetime,
        source_run_id: UUID,
        source_call_id: UUID | None,
        source_manifest_id: UUID | None,
    ) -> None:
        """A cache hit. Its own short transaction, and it does not copy the answer."""
        await self._trace.record(
            run_id,
            LLM_RESULT_CACHE_TOOL,
            result_cache_hit_request(
                operation,
                source_run_id=source_run_id,
                source_call_id=source_call_id,
                source_manifest_id=source_manifest_id,
            ),
            {},
            started_at,
            0,
        )


class UntracedLlmCalls:
    """``LlmCallTrace`` of rules simulations (#311): writes nothing.

    ``run_actions`` needs a Run, and a raw provider answer may quote the pasted code.
    """

    async def record_call(self, run_id: UUID, record: LlmCallRecord) -> None:
        return None

    async def record_result_cache_hit(
        self,
        run_id: UUID,
        operation: str,
        *,
        started_at: datetime,
        source_run_id: UUID,
        source_call_id: UUID | None,
        source_manifest_id: UUID | None,
    ) -> None:
        return None
