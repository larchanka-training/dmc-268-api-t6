from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from app.common.domain.run_enums import Engine, RunStatus
from app.modules.reviews.application.claim_verifier import VerificationStatus
from app.modules.reviews.application.finding_side import Side
from app.modules.reviews.application.get_metrics_summary import MetricsRange
from app.modules.reviews.application.review_output import Category, Effort, Severity
from app.modules.reviews.application.rules_simulation import (
    RulesSimulationMode,
    RulesSimulationRejectionCode,
    RulesSimulationStatus,
    SimulationStopReason,
)
from app.modules.reviews.application.run_trigger import RunTrigger
from app.modules.reviews.application.verdict import Verdict


def to_camel(value: str) -> str:
    head, *tail = value.split("_")
    return head + "".join(part.capitalize() for part in tail)


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(UTC)


# The same instant in UTC, so the JSON always ends in ``Z`` whatever zone the database
# session returned it in.
UtcDatetime = Annotated[datetime, AfterValidator(_to_utc)]


class ApiDto(BaseModel):
    model_config = ConfigDict(alias_generator=to_camel, populate_by_name=True)


class PullRequestDto(ApiDto):
    provider: Literal["github", "gitlab", "bitbucket"]
    repo: str
    number: int
    title: str
    url: str
    head_sha: str


class RunUsageDto(ApiDto):
    tokens_in: int
    tokens_out: int
    cost_usd: float


def _is_none(value: object) -> bool:
    return value is None


def _is_not_true(value: object) -> bool:
    # CONTRACT: only the bool True is shown; False and None are omitted, not sent.
    return value is not True


class RulesDiagnosticDto(ApiDto):
    """RULES_FORMAT_SPEC §9 in camelCase; ``limit``, ``actual``, ``patternIndex`` and
    ``excerpt`` are omitted, not null, when the error has none. ``actualIsLowerBound`` is
    sent only as ``true``, when ``actual`` is only a lower bound (such as the bytes of a blob
    read that stopped past the cap); an exact ``actual`` goes without it. ``message`` is
    English; the UI shows its own text for a ``code`` it knows (#341)."""

    code: str
    message: str
    line: int | None
    column: int | None
    retryable: bool
    limit: int | None = Field(default=None, exclude_if=_is_none)
    actual: int | None = Field(default=None, exclude_if=_is_none)
    actual_is_lower_bound: bool | None = Field(default=None, exclude_if=_is_not_true)
    pattern_index: int | None = Field(default=None, exclude_if=_is_none)
    excerpt: str | None = Field(default=None, exclude_if=_is_none)


class RunSessionDto(ApiDto):
    id: UUID
    provider: Literal["github", "gitlab", "bitbucket"]
    status: RunStatus
    engine: Engine
    attempt: int
    cancel_requested: bool
    trigger: RunTrigger
    created_at: UtcDatetime
    started_at: UtcDatetime | None
    finished_at: UtcDatetime | None
    error_code: str | None
    policy_diagnostic: RulesDiagnosticDto | None = None
    model: str | None
    action_count: int
    summary_only: bool
    usage: RunUsageDto
    triggered_by: str | None
    pull_request: PullRequestDto


class RunListDto(ApiDto):
    items: list[RunSessionDto]
    next_cursor: str | None


class ReviewCommentDto(ApiDto):
    id: UUID
    file: str
    old_line: int | None
    new_line: int | None
    end_line: int | None
    severity: Severity
    category: Category
    title: str
    body: str
    rule_name: str | None
    created_at: UtcDatetime


class RunActionDto(ApiDto):
    id: UUID
    run_id: UUID
    index: int
    tool: str
    request: dict[str, Any]
    response: Any | None
    response_ref: str | None
    started_at: UtcDatetime
    duration_ms: int


class DiffFileDto(ApiDto):
    filename: str
    patch: str | None


class FileLinesDto(ApiDto):
    path: str
    start_line: int
    lines: list[str]
    total_lines: int
    next_offset: int | None


class PullRequestDetailDto(PullRequestDto):
    author: str | None
    head_ref: str | None
    base_ref: str | None


class FindingViewDto(ApiDto):
    id: UUID
    file: str
    old_line: int | None
    new_line: int | None
    end_line: int | None
    side: Side
    severity: Severity
    category: Category
    title: str
    body: str
    suggestion: str | None
    confidence: float
    rule_name: str | None


class ReviewSummaryDto(ApiDto):
    problem: str
    done_well: str
    effort: Effort


class SeverityCountsDto(ApiDto):
    critical: int
    high: int
    medium: int
    low: int
    info: int


class RunBudgetDto(ApiDto):
    tokens_in: int
    tokens_out: int
    cost_usd: float
    token_limit: int
    cost_limit_usd: float


class RunDetailDto(RunSessionDto):
    pull_request: PullRequestDetailDto
    findings: list[FindingViewDto]
    summary: ReviewSummaryDto | None
    verdict: Verdict | None
    severity_counts: SeverityCountsDto
    budget: RunBudgetDto | None
    data_purged: bool


class LatestRunDto(ApiDto):
    id: UUID
    status: RunStatus
    verdict: Verdict | None


class PullRequestSummaryDto(ApiDto):
    number: int
    title: str
    url: str
    author: str | None
    head_sha: str
    updated_at: UtcDatetime
    latest_run: LatestRunDto | None


class PullRequestPageDto(ApiDto):
    items: list[PullRequestSummaryDto]
    next_cursor: str | None


class RunsByStatusDto(ApiDto):
    queued: int
    running: int
    publishing: int
    succeeded: int
    failed: int
    cancelled: int
    skipped: int


class PullsByVerdictDto(ApiDto):
    blocking: int
    attention: int
    clean: int
    no_verdict: int


class FindingsByCategoryDto(ApiDto):
    security: int
    correctness: int
    performance: int
    readability: int


class MetricsTotalsDto(ApiDto):
    runs_by_status: RunsByStatusDto
    pulls_by_verdict: PullsByVerdictDto
    findings_by_severity: SeverityCountsDto
    findings_by_category: FindingsByCategoryDto
    succeeded_average_duration_seconds: float
    tokens_in: int
    tokens_out: int
    cost_usd: float


class MetricsDayDto(ApiDto):
    day: date
    findings_by_category: FindingsByCategoryDto
    run_count: int
    average_duration_seconds: float
    cost_usd: float


class WorkspaceDailyBudgetDto(ApiDto):
    id: UUID
    name: str
    daily_budget_usd: float
    spent_today_usd: float
    paused: bool


class MetricsSummaryDto(ApiDto):
    range: MetricsRange
    totals: MetricsTotalsDto
    series: list[MetricsDayDto]
    workspaces: list[WorkspaceDailyBudgetDto]


class RulesSimulationCreateDto(ApiDto):
    """The pasted code or diff and the text that takes the role of ``.review/rules.md``."""

    model_config = ConfigDict(extra="forbid")

    mode: RulesSimulationMode
    path: str
    # The 64 KiB limit is checked by the use case: a schema error would echo the value.
    content: str = Field(min_length=1)
    rules_md: str


class RulesSimulationRequirementDto(ApiDto):
    start_line: int
    end_line: int
    check_id: str | None


class RulesSimulationFindingDto(ApiDto):
    path: str
    line: int
    start_line: int | None
    severity: Severity
    category: Category
    title: str
    body: str
    suggestion: str | None
    confidence: float
    rule_name: str | None
    verification: VerificationStatus | None
    requirement_refs: list[RulesSimulationRequirementDto] | None


class RulesSimulationRulesDto(ApiDto):
    source: str
    checksum: str


class RulesSimulationContextDto(ApiDto):
    path: str
    language: str | None
    tokens: int
    rules: list[RulesSimulationRulesDto]
    symbols: list[str] | None
    imports: list[str] | None


class RulesSimulationDto(ApiDto):
    id: UUID
    repository_id: UUID
    mode: RulesSimulationMode
    path: str
    status: RulesSimulationStatus
    error_code: str | None
    created_at: UtcDatetime
    finished_at: UtcDatetime | None
    findings: list[RulesSimulationFindingDto] | None
    stop_reason: SimulationStopReason | None
    context: RulesSimulationContextDto | None
    tokens_in: int
    tokens_out: int
    cost_usd: float


class RulesSimulationConflictDto(ApiDto):
    detail: Literal["active_simulation_exists"]
    id: UUID


class RulesSimulationBudgetPausedDto(ApiDto):
    detail: Literal["budget_paused"]


class RulesInputDiagnosticDto(ApiDto):
    code: str
    message: str
    line: int | None
    column: int | None
    retryable: bool
    limit: int | None
    actual: int | None


class RulesSimulationRejectionDto(ApiDto):
    detail: RulesSimulationRejectionCode
    limit: int | None
    actual: int | None
    diagnostics: list[RulesInputDiagnosticDto]
