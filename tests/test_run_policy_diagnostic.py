"""Parity and edge cases for RunSession.policyDiagnostic (#204, RULES_FORMAT_SPEC §9)."""

from __future__ import annotations

from typing import Literal

import pytest

from app.common.domain.run_enums import RunStatus
from app.modules.repositories.application.rules_status import RulesDiagnostic
from app.modules.reviews.api.dtos import RulesDiagnosticDto
from app.modules.reviews.application.policy_errors import (
    PolicyError,
    PolicyErrorCode,
    policy_diagnostic_from_run,
)
from app.modules.reviews.application.review_ignore import parse_review_ignore

_BASE_SHA = "b" * 40


def _as_wire(diagnostic: object) -> dict[str, object]:
    return RulesDiagnosticDto.model_validate(diagnostic, from_attributes=True).model_dump(
        by_alias=True
    )


def test_invalid_rules_file_diagnostic_matches_rules_status_byte_for_byte() -> None:
    """AC2: same invalid .review/rules.md and SHA yields identical RulesDiagnostic."""
    rules_md = "# Rules\n\n```review-ignore\nvalid/*.py\nbad[mask\n```\n"
    with pytest.raises(PolicyError) as exc_info:
        parse_review_ignore(rules_md, policy_base_sha=_BASE_SHA)
    error = exc_info.value

    trace_diagnostic = error.diagnostic()
    assert trace_diagnostic["excerpt"] == "bad[mask"

    from_rules_status = RulesDiagnostic.from_error(error, provider="github")
    from_run_session = policy_diagnostic_from_run(
        status=RunStatus.FAILED,
        error_code=error.code.value,
        error_message=error.message,
        provider="github",
        trace_diagnostic=trace_diagnostic,
    )
    assert from_run_session is not None
    assert _as_wire(from_run_session) == _as_wire(from_rules_status)
    assert _as_wire(from_run_session) == {
        "code": "policy_ignore_pattern_invalid",
        "message": (
            "The review-ignore block has a mask that is not allowed. "
            "Where: file `.review/rules.md`, line 5, column 4, mask `bad[mask`."
        ),
        "line": 5,
        "column": 4,
        "retryable": False,
        "patternIndex": 1,
        "excerpt": "bad[mask",
    }


@pytest.mark.parametrize("provider", ["github", "bitbucket"])
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            PolicyError(
                PolicyErrorCode.DOCUMENT_TOO_LARGE,
                "The policy document exceeds 65536 bytes",
                source_path=".review/rules.md",
                policy_base_sha=_BASE_SHA,
                limit=65_536,
                actual=69_632,
                actual_is_lower_bound=True,
            ),
            id="too_large_lower_bound",
        ),
        pytest.param(
            PolicyError(
                PolicyErrorCode.DOCUMENT_TOO_LARGE,
                "The policy document exceeds 65536 bytes",
                source_path="AGENTS.md",
                policy_base_sha=_BASE_SHA,
                limit=65_536,
                actual=70_000,
                actual_is_lower_bound=False,
            ),
            id="too_large_exact",
        ),
        pytest.param(
            PolicyError(
                PolicyErrorCode.MATCH_BUDGET_EXCEEDED,
                "The review-ignore matcher exceeded the per-path transition budget",
                source_path=".review/rules.md",
                policy_base_sha=_BASE_SHA,
                limit=8_000_000,
                actual=8_000_001,
                unit="transitions",
                actual_is_lower_bound=True,
            ),
            id="match_budget_transitions",
        ),
        pytest.param(
            PolicyError(
                PolicyErrorCode.FETCH_TRANSIENT,
                "provider returned 503",
                policy_base_sha=_BASE_SHA,
            ),
            id="fetch_transient",
        ),
    ],
)
def test_policy_diagnostic_matches_rules_status_across_error_shapes(
    provider: Literal["github", "bitbucket"], error: PolicyError
) -> None:
    expected = RulesDiagnostic.from_error(error, provider=provider)
    actual = policy_diagnostic_from_run(
        status=RunStatus.FAILED,
        error_code=error.code.value,
        error_message=error.message,
        provider=provider,
        trace_diagnostic=error.diagnostic(),
    )
    assert actual is not None
    assert _as_wire(actual) == _as_wire(expected)


def test_policy_error_diagnostic_omits_excerpt_when_absent() -> None:
    error = PolicyError(
        PolicyErrorCode.IGNORE_BLOCK_UNCLOSED,
        "Unclosed review-ignore block",
        source_path=".review/rules.md",
        policy_base_sha=_BASE_SHA,
        line=4,
    )
    assert "excerpt" not in error.diagnostic()


def test_fallback_without_trace_diagnostic_uses_safe_detail() -> None:
    error = PolicyError(
        PolicyErrorCode.PROMPT_BUDGET_EXCEEDED,
        "The rendered policy documents exceed the token budget",
        limit=12_000,
        actual=14_500,
    )
    diagnostic = policy_diagnostic_from_run(
        status=RunStatus.FAILED,
        error_code=error.code.value,
        error_message=error.message,
        provider="gitlab",
        trace_diagnostic=None,
    )
    assert diagnostic is not None
    assert _as_wire(diagnostic) == {
        "code": "policy_prompt_budget_exceeded",
        "message": (
            "The rules documents do not fit in the model context in full. "
            "Where: actual 14500, allowed 12000."
        ),
        "line": None,
        "column": None,
        "retryable": False,
    }


@pytest.mark.parametrize(
    ("status", "error_code"),
    [
        (RunStatus.SUCCEEDED, None),
        (RunStatus.RUNNING, None),
        (RunStatus.FAILED, "llm_timeout"),
        (RunStatus.FAILED, None),
        (RunStatus.SKIPPED, "all_changes_ignored"),
        (RunStatus.CANCELLED, "user_cancelled"),
    ],
)
def test_non_policy_runs_have_null_policy_diagnostic(
    status: RunStatus, error_code: str | None
) -> None:
    assert (
        policy_diagnostic_from_run(
            status=status,
            error_code=error_code,
            error_message="some error | file `.review/rules.md`",
            provider="github",
            trace_diagnostic={"code": "policy_ignore_pattern_invalid"},
        )
        is None
    )


def test_mismatched_trace_code_falls_back_to_run_error_detail() -> None:
    diagnostic = policy_diagnostic_from_run(
        status=RunStatus.FAILED,
        error_code="policy_document_decode_error",
        error_message="bad utf-8 | file `.review/rules.md`",
        provider="github",
        trace_diagnostic={"code": "policy_ignore_pattern_invalid", "line": 4, "column": 2},
    )
    assert diagnostic is not None
    assert _as_wire(diagnostic) == {
        "code": "policy_document_decode_error",
        "message": (
            "The rules document must be valid UTF-8. Fix the encoding. "
            "Where: file `.review/rules.md`."
        ),
        "line": None,
        "column": None,
        "retryable": False,
    }


def test_malformed_trace_types_are_filtered_to_safe_defaults() -> None:
    diagnostic = policy_diagnostic_from_run(
        status=RunStatus.FAILED,
        error_code="policy_document_too_large",
        error_message=None,
        provider="github",
        trace_diagnostic={
            "code": "policy_document_too_large",
            "source_path": 123,
            "line": True,
            "column": 0,
            "pattern_index": -1,
            "limit": -5,
            "actual": "bad",
            "actual_is_lower_bound": "yes",
            "excerpt": 456,
            "retryable": "yes",
        },
    )
    assert diagnostic is not None
    assert _as_wire(diagnostic) == {
        "code": "policy_document_too_large",
        "message": (
            "The rules document is over 64 KiB. A review will not run with it;"
            " make the document smaller."
        ),
        "line": None,
        "column": None,
        "retryable": False,
    }
