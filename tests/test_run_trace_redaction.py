"""Verify unexpected exception messages are redacted in ``run_actions`` responses (#299)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any
from uuid import UUID

import pytest

from app.modules.reviews.application.policy_errors import PolicyError, PolicyErrorCode
from app.modules.reviews.application.rag_index import OpenReviewIndex, RagReadiness
from app.modules.reviews.application.run_failures import RunFailure
from app.modules.reviews.application.run_trace import REDACTED_STEP_ERROR_MESSAGE, traced_step
from tests.test_review_context_stage import Trace
from tests.test_review_context_stage import _stage as _context_stage

RUN_ID = UUID(int=299)
_SECRET = "postgresql://user:supersecret@db.internal:5432/prod SELECT * FROM secrets"


class _RecordingTrace:
    def __init__(self) -> None:
        self.records: list[tuple[str, Any]] = []

    async def record(
        self,
        run_id: UUID,
        tool: str,
        request: dict[str, Any],
        response: Any,
        started_at: datetime,
        duration_ms: int,
    ) -> None:
        self.records.append((tool, response))


def test_traced_step_redacts_unexpected_exception_and_keeps_policy_diagnostic() -> None:
    trace = _RecordingTrace()

    async def scenario() -> None:
        with pytest.raises(RuntimeError):
            async with traced_step(trace, RUN_ID, "context.build", {}):
                raise RuntimeError(_SECRET)
        with pytest.raises(RunFailure):
            async with traced_step(trace, RUN_ID, "vcs.fetch_diff", {}):
                raise RunFailure("diff_fetch_failed", "GitHub answered 502")
        with pytest.raises(PolicyError):
            async with traced_step(trace, RUN_ID, "policy.load", {}):
                raise PolicyError(
                    PolicyErrorCode.IGNORE_PATTERN_INVALID,
                    "invalid ignore pattern",
                    policy_base_sha="b" * 40,
                )

    asyncio.run(scenario())

    assert trace.records[0] == (
        "context.build",
        {"error": {"type": "RuntimeError", "message": REDACTED_STEP_ERROR_MESSAGE}},
    )
    assert trace.records[1] == (
        "vcs.fetch_diff",
        {
            "error": {
                "type": "RunFailure",
                "message": "diff_fetch_failed: GitHub answered 502",
                "code": "diff_fetch_failed",
            }
        },
    )
    policy_error = trace.records[2][1]["error"]
    assert policy_error["type"] == "PolicyError"
    assert policy_error["message"] == "policy_ignore_pattern_invalid: invalid ignore pattern"
    assert policy_error["diagnostic"]["code"] == PolicyErrorCode.IGNORE_PATTERN_INVALID.value


def test_context_rag_and_build_failures_redact_exception_text() -> None:
    class _FailingRag(OpenReviewIndex):
        def __init__(self) -> None:
            pass

        async def execute(self, repository_id: UUID) -> RagReadiness:
            raise RuntimeError(_SECRET)

    class _FailingBuilder:
        async def execute(self, **kwargs: object) -> object:
            raise RuntimeError(_SECRET)

    trace = Trace()
    stage = _context_stage(trace, rag=_FailingRag())
    stage._context_builder = lambda run: _FailingBuilder()  # type: ignore[assignment,return-value]

    assert asyncio.run(stage.run(RUN_ID)) is None

    by_tool = {name: resp for name, _, resp in trace.steps}
    assert by_tool["context.rag"] == {
        "error": {"type": "RuntimeError", "message": REDACTED_STEP_ERROR_MESSAGE}
    }
    assert by_tool["context.build"]["error"] == {
        "type": "RuntimeError",
        "message": REDACTED_STEP_ERROR_MESSAGE,
    }
    assert "supersecret" not in str(by_tool)
    assert "SELECT * FROM secrets" not in str(by_tool)
