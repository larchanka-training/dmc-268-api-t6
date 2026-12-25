"""Policy failures of a run and their diagnostics (RULES_FORMAT_SPEC §9)."""

from __future__ import annotations

import unicodedata
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from typing import Any, Literal

from app.common.domain.run_enums import RunStatus
from app.modules.reviews.application.run_failures import RunFailure


class PolicyErrorCode(StrEnum):
    DOCUMENT_TOO_LARGE = "policy_document_too_large"
    DOCUMENT_DECODE_ERROR = "policy_document_decode_error"
    DOCUMENT_CONTROL_CHARACTER = "policy_document_control_character"
    DOCUMENT_TYPE_UNSUPPORTED = "policy_document_type_unsupported"
    IGNORE_BLOCK_DUPLICATE = "policy_ignore_block_duplicate"
    IGNORE_BLOCK_NESTED = "policy_ignore_block_nested"
    IGNORE_BLOCK_UNCLOSED = "policy_ignore_block_unclosed"
    IGNORE_INFO_INVALID = "policy_ignore_info_invalid"
    IGNORE_PATTERN_INVALID = "policy_ignore_pattern_invalid"
    IGNORE_LIMIT_EXCEEDED = "policy_ignore_limit_exceeded"
    PATH_INVALID = "policy_path_invalid"
    MATCH_BUDGET_EXCEEDED = "policy_match_budget_exceeded"
    PROMPT_BUDGET_EXCEEDED = "policy_prompt_budget_exceeded"
    ACCESS_DENIED = "policy_access_denied"
    REVISION_UNAVAILABLE = "policy_revision_unavailable"
    FETCH_TRANSIENT = "policy_fetch_transient"
    RATE_LIMITED = "policy_rate_limited"
    SNAPSHOT_INTEGRITY_ERROR = "policy_snapshot_integrity_error"
    CONTEXT_VIOLATION = "policy_context_violation"


RETRYABLE_POLICY_ERROR_CODES = frozenset(
    {PolicyErrorCode.FETCH_TRANSIENT, PolicyErrorCode.RATE_LIMITED}
)


# Separates the technical message from the author-facing location in a stored message.
POLICY_DETAIL_SEPARATOR = " | "


def policy_error_detail(error_message: str | None) -> str | None:
    """The author-facing location of a stored policy failure, when it has one."""
    if not error_message or POLICY_DETAIL_SEPARATOR not in error_message:
        return None
    return error_message.split(POLICY_DETAIL_SEPARATOR, 1)[1]


_MAX_EXCERPT_CHARS = 80


def _safe_excerpt(text: str) -> str:
    """A short quote of author-written text that cannot break the markup around it."""
    cleaned = "".join(
        "?" if unicodedata.category(char) == "Cc" else "'" if char == "`" else char for char in text
    )
    return cleaned if len(cleaned) <= _MAX_EXCERPT_CHARS else cleaned[:_MAX_EXCERPT_CHARS] + "..."


class PolicyError(RunFailure):
    """A policy failure; the message is safe to show and never carries document content.

    The message ends with where the problem is: the document, the line and position,
    the offending mask, and the limit with the actual value when they are known. The
    mask is the only author-written text quoted, shortened and made safe for markup.
    When the count stopped at the limit (``actual_is_lower_bound``), the message says
    only that the limit was exceeded and never shows the stopped count as exact.
    """

    def __init__(
        self,
        code: PolicyErrorCode,
        message: str,
        *,
        source_path: str | None = None,
        policy_base_sha: str | None = None,
        line: int | None = None,
        column: int | None = None,
        pattern_index: int | None = None,
        limit: int | None = None,
        actual: int | None = None,
        excerpt: str | None = None,
        retry_after: timedelta | None = None,
        unit: str | None = None,
        actual_is_lower_bound: bool = False,
        http_status: int | None = None,
        pin_head: bool = False,
    ) -> None:
        parts = []
        if source_path is not None:
            parts.append(f"file `{source_path}`")
        if line is not None:
            parts.append(f"line {line}")
        if column is not None:
            parts.append(f"column {column}")
        if excerpt is not None:
            parts.append(f"mask `{_safe_excerpt(excerpt)}`")
        allowed = f"allowed {limit} {unit}" if unit else f"allowed {limit}"
        if limit is not None and actual_is_lower_bound:
            parts.append(f"actual more than {limit}, {allowed}")
        elif actual is not None and limit is not None:
            parts.append(f"actual {actual}, {allowed}")
        elif limit is not None:
            parts.append(allowed)
        detail = ", ".join(parts)
        safe_message = message
        if detail:
            message = f"{message}{POLICY_DETAIL_SEPARATOR}{detail}"
        super().__init__(code.value, message, retry_after=retry_after)
        self.code = code
        self.safe_message = safe_message
        self.source_path = source_path
        self.policy_base_sha = policy_base_sha
        self.line = line
        self.column = column
        self.pattern_index = pattern_index
        self.limit = limit
        self.actual = actual
        # The offending mask as quoted in the message: shortened and safe for markup.
        self.excerpt = None if excerpt is None else _safe_excerpt(excerpt)
        self.unit = unit
        self.actual_is_lower_bound = actual_is_lower_bound
        self.http_status = http_status
        self.pin_head = pin_head

    @property
    def retryable(self) -> bool:
        return self.code in RETRYABLE_POLICY_ERROR_CODES

    def located(self, source_path: str) -> PolicyError:
        """The same failure in a document its raise site could not name (a blob read)."""
        return PolicyError(
            self.code,
            self.safe_message,
            source_path=source_path,
            policy_base_sha=self.policy_base_sha,
            line=self.line,
            column=self.column,
            pattern_index=self.pattern_index,
            limit=self.limit,
            actual=self.actual,
            excerpt=self.excerpt,
            retry_after=self.retry_after,
            unit=self.unit,
            actual_is_lower_bound=self.actual_is_lower_bound,
            http_status=self.http_status,
            pin_head=self.pin_head,
        )

    def diagnostic(self) -> dict[str, str | int | bool | None]:
        """The RFS §9 diagnostic for the trace; its message has no location, unknowns are null.

        ``actual_is_lower_bound`` marks an ``actual`` that is only the count where a read
        stopped, so the trace never shows it as the exact size. ``excerpt`` is included when
        the failure names an offending mask so ``RunSession.policyDiagnostic`` matches
        ``RulesStatus`` (#204).
        """
        payload: dict[str, str | int | bool | None] = {
            "code": self.code.value,
            "source_path": self.source_path,
            "policy_base_sha": self.policy_base_sha,
            "message": self.safe_message,
            "line": self.line,
            "column": self.column,
            "pattern_index": self.pattern_index,
            "limit": self.limit,
            "actual": self.actual,
            "actual_is_lower_bound": self.actual_is_lower_bound,
            "retryable": self.retryable,
        }
        if self.excerpt is not None:
            payload["excerpt"] = self.excerpt
        return payload


# The English texts shared by RulesStatus (#341) and RunSession.policyDiagnostic (#204).
# The UI shows its own text for a code it knows, in the language of the interface, and this
# one only for a code it does not know yet; the check-run keeps its own Russian texts.
_STATUS_TEXTS: dict[PolicyErrorCode, str] = {
    PolicyErrorCode.DOCUMENT_TOO_LARGE: (
        "The rules document is over 64 KiB. A review will not run with it;"
        " make the document smaller."
    ),
    PolicyErrorCode.DOCUMENT_DECODE_ERROR: (
        "The rules document must be valid UTF-8. Fix the encoding."
    ),
    PolicyErrorCode.DOCUMENT_CONTROL_CHARACTER: (
        "The rules document has a control character that is not allowed."
    ),
    PolicyErrorCode.DOCUMENT_TYPE_UNSUPPORTED: (
        "The rules document must be a regular file in Git."
    ),
    PolicyErrorCode.IGNORE_BLOCK_DUPLICATE: (
        ".review/rules.md may have only one review-ignore block."
    ),
    PolicyErrorCode.IGNORE_BLOCK_NESTED: (
        "The review-ignore block must be at the top level of .review/rules.md."
    ),
    PolicyErrorCode.IGNORE_BLOCK_UNCLOSED: (
        "The review-ignore block in .review/rules.md is not closed."
    ),
    PolicyErrorCode.IGNORE_INFO_INVALID: "review-ignore takes no extra parameters.",
    PolicyErrorCode.IGNORE_PATTERN_INVALID: (
        "The review-ignore block has a mask that is not allowed."
    ),
    PolicyErrorCode.IGNORE_LIMIT_EXCEEDED: (
        "The review-ignore block has too many masks, or a mask is too long."
    ),
    PolicyErrorCode.PATH_INVALID: "The changes have a file path that is not allowed.",
    PolicyErrorCode.MATCH_BUDGET_EXCEEDED: (
        "The review-ignore masks are too costly to check. Simplify the rules."
    ),
    PolicyErrorCode.PROMPT_BUDGET_EXCEEDED: (
        "The rules documents do not fit in the model context in full."
    ),
    PolicyErrorCode.ACCESS_DENIED: "No access to the rules documents of the repository.",
    PolicyErrorCode.REVISION_UNAVAILABLE: (
        "The default branch revision is unavailable: GitHub did not confirm whether the"
        " rules file exists."
    ),
    PolicyErrorCode.FETCH_TRANSIENT: "Could not read the rules documents from GitHub.",
    PolicyErrorCode.RATE_LIMITED: "GitHub limited the request rate while reading the rules.",
    PolicyErrorCode.SNAPSHOT_INTEGRITY_ERROR: "The rules snapshot is damaged or inconsistent.",
    PolicyErrorCode.CONTEXT_VIOLATION: "A forbidden source got into the model context.",
}
_NON_GITHUB_STATUS_TEXTS: dict[PolicyErrorCode, str] = {
    PolicyErrorCode.REVISION_UNAVAILABLE: (
        "The default branch revision is unavailable: the provider did not confirm whether"
        " the rules file exists."
    ),
    PolicyErrorCode.FETCH_TRANSIENT: "Could not read the rules documents from the provider.",
    PolicyErrorCode.RATE_LIMITED: (
        "The provider limited the request rate while reading the rules."
    ),
}


def format_policy_status_text(
    code: PolicyErrorCode,
    *,
    provider: Literal["github", "gitlab", "bitbucket"],
    source_path: str | None = None,
    line: int | None = None,
    column: int | None = None,
    excerpt: str | None = None,
    limit: int | None = None,
    actual: int | None = None,
    actual_is_lower_bound: bool = False,
    unit: str | None = None,
) -> str:
    """English author-facing text for a policy error and its safe source location."""
    parts = []
    if source_path is not None:
        parts.append(f"file `{source_path}`")
    if line is not None:
        parts.append(f"line {line}")
    if column is not None:
        parts.append(f"column {column}")
    if excerpt is not None:
        parts.append(f"mask `{excerpt}`")
    allowed = f"allowed {limit} {unit}" if unit else f"allowed {limit}"
    if limit is not None and actual_is_lower_bound:
        parts.append(f"actual more than {limit}, {allowed}")
    elif actual is not None and limit is not None:
        parts.append(f"actual {actual}, {allowed}")
    elif limit is not None:
        parts.append(allowed)
    github_text = _STATUS_TEXTS.get(code, code.value)
    text = _NON_GITHUB_STATUS_TEXTS.get(code, github_text) if provider != "github" else github_text
    return f"{text} Where: {', '.join(parts)}." if parts else text


def policy_error_status_text(
    error: PolicyError, *, provider: Literal["github", "gitlab", "bitbucket"]
) -> str:
    """The English author-facing text of a ``PolicyError`` (shared by rules status and runs)."""
    return format_policy_status_text(
        error.code,
        provider=provider,
        source_path=error.source_path,
        line=error.line,
        column=error.column,
        excerpt=error.excerpt,
        limit=error.limit,
        actual=error.actual,
        actual_is_lower_bound=error.actual_is_lower_bound,
        unit=error.unit,
    )


@dataclass(frozen=True)
class PolicyDiagnostic:
    """One RULES_FORMAT_SPEC §9 diagnostic in the public ``RulesDiagnostic`` shape (#204)."""

    code: str
    message: str
    line: int | None
    column: int | None
    retryable: bool
    limit: int | None = None
    actual: int | None = None
    actual_is_lower_bound: bool = False
    pattern_index: int | None = None
    excerpt: str | None = None


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _opt_int(value: Any, *, minimum: int = 0) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        return None
    return value


def _opt_bool(value: Any, *, default: bool) -> bool:
    return value if isinstance(value, bool) else default


def policy_diagnostic_from_run(
    *,
    status: RunStatus,
    error_code: str | None,
    error_message: str | None,
    provider: Literal["github", "gitlab", "bitbucket"],
    trace_diagnostic: dict[str, Any] | None,
) -> PolicyDiagnostic | None:
    """Build ``RunSession.policyDiagnostic`` from the stored trace diagnostic or run error.

    Reuses the exact ``response.error.diagnostic`` dict written by ``traced_step``
    (``run_trace.py``) and formats ``message`` with the same helper as ``RulesStatus`` so
    both endpoints agree on the same file and SHA. Non-policy runs return ``None``.
    """
    if status is not RunStatus.FAILED or error_code is None:
        return None
    try:
        code = PolicyErrorCode(error_code)
    except ValueError:
        return None
    if isinstance(trace_diagnostic, dict) and trace_diagnostic.get("code") == code.value:
        source_path = _opt_str(trace_diagnostic.get("source_path"))
        line = _opt_int(trace_diagnostic.get("line"), minimum=1)
        column = _opt_int(trace_diagnostic.get("column"), minimum=1)
        pattern_index = _opt_int(trace_diagnostic.get("pattern_index"), minimum=0)
        limit = _opt_int(trace_diagnostic.get("limit"), minimum=0)
        actual = _opt_int(trace_diagnostic.get("actual"), minimum=0)
        actual_is_lower_bound = _opt_bool(
            trace_diagnostic.get("actual_is_lower_bound"), default=False
        )
        excerpt = _opt_str(trace_diagnostic.get("excerpt"))
        retryable = _opt_bool(
            trace_diagnostic.get("retryable"), default=code in RETRYABLE_POLICY_ERROR_CODES
        )
        unit = "transitions" if code is PolicyErrorCode.MATCH_BUDGET_EXCEEDED else None
        message = format_policy_status_text(
            code,
            provider=provider,
            source_path=source_path,
            line=line,
            column=column,
            excerpt=excerpt,
            limit=limit,
            actual=actual,
            actual_is_lower_bound=actual_is_lower_bound,
            unit=unit,
        )
        return PolicyDiagnostic(
            code=code.value,
            message=message,
            line=line,
            column=column,
            retryable=retryable,
            limit=limit,
            actual=actual,
            actual_is_lower_bound=actual_is_lower_bound,
            pattern_index=pattern_index,
            excerpt=excerpt,
        )
    base_text = format_policy_status_text(code, provider=provider)
    detail = policy_error_detail(error_message)
    message = f"{base_text} Where: {detail}." if detail else base_text
    return PolicyDiagnostic(
        code=code.value,
        message=message,
        line=None,
        column=None,
        retryable=code in RETRYABLE_POLICY_ERROR_CODES,
    )
