"""Strict model-output contract and publication use case for a review run."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol, TypeGuard, get_args
from uuid import UUID

from markdown_it import MarkdownIt
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.common.application.unit_of_work import UnitOfWork
from app.modules.reviews.application.ast_symbols import SuggestionParser
from app.modules.reviews.application.suggestion_validator import (
    preload_suggestion_blobs,
    validate_review_suggestions,
)
from app.modules.reviews.application.verdict import SeverityThresholdValue

if TYPE_CHECKING:
    from app.modules.reviews.application.claim_verifier import VerificationStatus
    from app.modules.reviews.application.diff_map import DiffMap
    from app.modules.reviews.application.finding_identity import (
        PublishedBodyEntry,
        PublishedInlineEntry,
    )
    from app.modules.reviews.application.findings_post_processor import (
        ProcessedFinding,
        ProcessedReviewOutput,
    )
    from app.modules.reviews.application.get_run_file_lines import BlobCache
    from app.modules.reviews.application.policy_snapshot import CallManifest, PolicySnapshot
    from app.modules.reviews.application.prompt_builder import ChangedFile, PullRequestMeta
    from app.modules.reviews.application.run_coverage import RunCoverage

type Severity = Literal["critical", "high", "medium", "low", "info"]
type Category = Literal["security", "correctness", "performance", "readability"]
type Effort = Literal["none", "small", "medium", "large"]
DropReason = Literal[
    "lint_pattern",
    "duplicate",
    "severity_threshold",
    "unknown_path",
    "ignored_file",
    "wrong_side",
    "left_anchor_unsupported",
    "line_absent",
    "cross_hunk_range",
    "range_gap",
    "anchor_not_visible",
    "incomplete_diff",
    "unsupported_provider_anchor",
    "evidence_not_shown",
    "evidence_source_disallowed",
    "revision_mismatch",
    "insufficient_context",
    "contradicted",
]
Bucket = Literal["inline", "body_only", "suppressed", "dropped"]
_VALID_DROP_REASONS: frozenset[str] = frozenset(get_args(DropReason))
_LOGGER = logging.getLogger(__name__)


def _is_drop_reason(value: object) -> TypeGuard[DropReason]:
    return isinstance(value, str) and value in _VALID_DROP_REASONS


_STRICT = ConfigDict(extra="forbid", strict=True)
_SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}


def finding_order_key(severity: Severity, confidence: float) -> tuple[int, float]:
    """The shared severity and confidence order for review findings."""
    return _SEVERITY_RANK[severity], -confidence


class ReviewFinding(BaseModel):
    """One schema-checked finding produced by the review model."""

    model_config = _STRICT

    path: Annotated[str, Field(min_length=1)]
    line: Annotated[int, Field(ge=1)]
    start_line: Annotated[int | None, Field(ge=1)]
    severity: Severity
    category: Category
    title: Annotated[str, Field(min_length=1, max_length=80)]
    body: Annotated[str, Field(min_length=1, max_length=1200)]
    suggestion: str | None
    confidence: Annotated[float, Field(ge=0, le=1)]
    rule_name: str | None

    @model_validator(mode="after")
    def validate_range(self) -> ReviewFinding:
        """A multi-line anchor always has a strictly earlier start line."""
        if self.start_line is not None and self.start_line >= self.line:
            raise ValueError("start_line must be strictly earlier than line")
        if self.title.endswith("."):
            raise ValueError("title must not end with a period")
        title_lines = self.title.splitlines()
        if len(title_lines) != 1 or title_lines[0] != self.title:
            raise ValueError("title must be one line")
        return self


class ReviewSummary(BaseModel):
    """The required summary that becomes the review body."""

    model_config = _STRICT

    problem: Annotated[str, Field(min_length=1)]
    done_well: Annotated[str, Field(min_length=1)]
    effort: Effort

    @model_validator(mode="after")
    def validate_sentence_limit(self) -> ReviewSummary:
        """Enforce the exact one- and two-sentence summary contract."""
        problem_sentences = _sentence_count(self.problem)
        done_well_sentences = _sentence_count(self.done_well)
        if problem_sentences != 1:
            raise ValueError("problem must contain exactly one sentence")
        if not 1 <= done_well_sentences <= 2:
            raise ValueError("done_well must contain one or two sentences")
        return self


class ReviewOutput(BaseModel):
    """The complete closed ReviewOutput response contract."""

    model_config = _STRICT

    findings: Annotated[list[ReviewFinding], Field(max_length=10)]
    summary: ReviewSummary

    @model_validator(mode="after")
    def validate_finding_order(self) -> ReviewOutput:
        """Require the documented severity/confidence order from the model."""
        ordering = [finding_order_key(item.severity, item.confidence) for item in self.findings]
        if ordering != sorted(ordering):
            raise ValueError("findings must be severity then confidence ordered")
        return self


class EvidenceRef(BaseModel):
    """A direct coordinate reference to code shown in the call manifest."""

    model_config = _STRICT

    block_id: Annotated[str, Field(min_length=1, max_length=128)]
    start_line: Annotated[int, Field(ge=1)]
    end_line: Annotated[int, Field(ge=1)]

    @model_validator(mode="after")
    def validate_range(self) -> EvidenceRef:
        if self.start_line > self.end_line:
            raise ValueError("start_line must be <= end_line")
        return self


class RequirementRef(BaseModel):
    """A reference to an existing rule requirement or service default check."""

    model_config = _STRICT

    block_id: Annotated[str, Field(min_length=1, max_length=128)]
    start_line: Annotated[int, Field(ge=1)]
    end_line: Annotated[int, Field(ge=1)]
    check_id: Annotated[str | None, Field(min_length=1, max_length=128)]

    @model_validator(mode="after")
    def validate_range(self) -> RequirementRef:
        if self.start_line > self.end_line:
            raise ValueError("start_line must be <= end_line")
        return self


ALLOWED_V2_RULE_NAMES = frozenset({".review/rules.md", "AGENTS.md"})
_SERVICE_DEFAULTS_ID_RE = re.compile(r"\A[a-zA-Z0-9_\-]+\Z")


def is_valid_service_defaults_id(rule_id: str) -> bool:
    """Accept nonempty ASCII IDs verbatim; manifest validation owns membership."""
    return _SERVICE_DEFAULTS_ID_RE.fullmatch(rule_id) is not None


class ReviewFindingV2(BaseModel):
    """ReviewOutput v2 finding with required evidence references and strict rule attribution."""

    model_config = _STRICT

    path: Annotated[str, Field(min_length=1, max_length=1024)]
    line: Annotated[int, Field(ge=1)]
    start_line: Annotated[int | None, Field(ge=1)]
    severity: Severity
    category: Category
    title: Annotated[str, Field(min_length=1, max_length=80)]
    body: Annotated[str, Field(min_length=1, max_length=1200)]
    suggestion: str | None
    confidence: Annotated[float, Field(ge=0, le=1)]
    rule_name: Annotated[str | None, Field(max_length=128)]
    evidence_refs: Annotated[list[EvidenceRef], Field(min_length=1, max_length=8)]

    @model_validator(mode="after")
    def validate_range_and_rule(self) -> ReviewFindingV2:
        if self.start_line is not None and self.start_line >= self.line:
            raise ValueError("start_line must be strictly earlier than line")
        if self.title.endswith("."):
            raise ValueError("title must not end with a period")
        title_lines = self.title.splitlines()
        if len(title_lines) != 1 or title_lines[0] != self.title:
            raise ValueError("title must be one line")
        if self.rule_name is not None:
            if self.rule_name in ALLOWED_V2_RULE_NAMES:
                pass
            elif self.rule_name.startswith("service-defaults:"):
                rule_id = self.rule_name.removeprefix("service-defaults:")
                if not is_valid_service_defaults_id(rule_id):
                    raise ValueError(
                        "rule_name format for service-defaults must be 'service-defaults:<ID>' "
                        "where <ID> contains only letters, digits, underscores, or hyphens"
                    )
            else:
                raise ValueError(
                    "rule_name must be '.review/rules.md', 'AGENTS.md', "
                    "'service-defaults:<ID>', or null"
                )
        return self


class ReviewOutputV2(BaseModel):
    """The closed ReviewOutput v2 response contract with evidence refs."""

    model_config = _STRICT

    findings: Annotated[list[ReviewFindingV2], Field(max_length=10)]
    summary: ReviewSummary

    @model_validator(mode="after")
    def validate_finding_order(self) -> ReviewOutputV2:
        ordering = [finding_order_key(item.severity, item.confidence) for item in self.findings]
        if ordering != sorted(ordering):
            raise ValueError("findings must be severity then confidence ordered")
        return self


def _right_hunk_ranges(shown_line_numbers: set[int]) -> tuple[tuple[int, int], ...]:
    """Return contiguous (start, end) ranges of right-side diff hunks."""
    right_nums = sorted(shown_line_numbers)
    ranges: list[tuple[int, int]] = []
    start = prev = right_nums[0]
    for num in right_nums[1:]:
        if num - prev > 1:
            ranges.append((start, prev))
            start = num
        prev = num
    ranges.append((start, prev))
    return tuple(ranges)


def validate_v2_coordinates(
    finding: ReviewFindingV2,
    changed_files: tuple[ChangedFile, ...],
    *,
    original_files: tuple[ChangedFile, ...],
    ignored_paths: frozenset[str] = frozenset(),
    binary_paths: frozenset[str] = frozenset(),
) -> tuple[bool, DropReason | None]:
    """Validate finding coordinates against pre-fit hunks and post-fit visibility (CVS §6.2).

    ``ignored_paths``: the names of changed files the policy stage proved ignored. An anchor
    on one is ``ignored_file`` before any check of its line: their text is never shown.
    ``binary_paths``: the names of proven non-ignored binary changed files. A binary anchor
    has no lines on the diff and drops as ``line_absent`` (CVS §6.2), not ``unknown_path``.
    """
    line = finding.line
    start_line = finding.start_line

    if finding.path in ignored_paths:
        return False, "ignored_file"
    if finding.path in binary_paths:
        return False, "line_absent"
    orig_file = next((f for f in original_files if f.path == finding.path), None)
    if orig_file is None:
        return False, "unknown_path"
    orig_right_lines = {dl.number for dl in orig_file.lines if dl.type != "removed"}
    if line not in orig_right_lines:
        return False, "line_absent"
    if start_line is not None:
        if start_line not in orig_right_lines:
            return False, "line_absent"
        orig_hunks = _right_hunk_ranges(orig_right_lines)
        start_hunk = next(
            idx for idx, (h_start, h_end) in enumerate(orig_hunks) if h_start <= start_line <= h_end
        )
        end_hunk = next(
            idx for idx, (h_start, h_end) in enumerate(orig_hunks) if h_start <= line <= h_end
        )
        if start_hunk != end_hunk:
            return False, "cross_hunk_range"
    file_match = next((f for f in changed_files if f.path == finding.path), None)
    if file_match is None:
        return False, "anchor_not_visible"
    shown_line_numbers = {dl.number for dl in file_match.lines if dl.type != "removed"}
    check_start = start_line if start_line is not None else line
    if any(n not in shown_line_numbers for n in range(check_start, line + 1)):
        return False, "anchor_not_visible"
    return True, None


def validate_v2_attribution(
    finding: ReviewFindingV2,
    manifest: CallManifest,
    *,
    pr_meta: PullRequestMeta | None = None,
    policy_snapshot: PolicySnapshot | None = None,
) -> tuple[bool, DropReason | None]:
    """Validate that finding evidence and policy references exist in the call manifest.

    With ``policy_snapshot`` a policy document must also have content by the snapshot's
    own test: a whitespace-only document is shown as lines but counts as empty.
    """
    for ref in finding.evidence_refs:
        block = manifest.get_block(ref.block_id)
        if block is None:
            return False, "evidence_not_shown"
        if block.source_role not in {
            "diff",
            "source_excerpt",
            "ast_excerpt",
            "retrieved_excerpt",
        }:
            return False, "evidence_source_disallowed"
        if block.revision is not None and pr_meta is not None:
            expected_rev = pr_meta.diff_old_sha if block.side == "LEFT" else pr_meta.head_sha
            # Fail closed like LEFT (D7, #144): without a revision no block passes.
            if not expected_rev or block.revision != expected_rev:
                return False, "revision_mismatch"
        if not manifest.is_range_shown(ref.block_id, ref.start_line, ref.end_line):
            return False, "evidence_not_shown"

    # A policy document is citable only when the prompt showed it with content: an empty
    # document keeps a zero-line block in the manifest, a missing one has no block (#130).
    if finding.rule_name == ".review/rules.md":
        rules_blocks = [b for b in manifest.blocks if b.source_kind == "repository_rules"]
        if (
            not rules_blocks
            or not any(b.shown_line_count > 0 for b in rules_blocks)
            or (policy_snapshot is not None and not policy_snapshot.has_custom_rules)
        ):
            return False, "evidence_source_disallowed"
    elif finding.rule_name == "AGENTS.md":
        agents_blocks = [
            b for b in manifest.blocks if b.source_kind == "project_conventions_document"
        ]
        if (
            not agents_blocks
            or not any(b.shown_line_count > 0 for b in agents_blocks)
            or (policy_snapshot is not None and not policy_snapshot.has_agents_doc)
        ):
            return False, "evidence_source_disallowed"
    elif finding.rule_name and finding.rule_name.startswith("service-defaults:"):
        has_defaults = any(b.source_role == "service_defaults" for b in manifest.blocks)
        if not has_defaults:
            return False, "evidence_source_disallowed"

    return True, None


class InvalidReviewOutput(ValueError):
    """A provider answer did not satisfy the immutable ReviewOutput contract."""


def parse_review_output(raw_output: Mapping[str, object] | str | bytes) -> ReviewOutput:
    """Parse provider JSON without letting malformed output reach persistence."""
    try:
        data: object = (
            json.loads(raw_output) if isinstance(raw_output, (str, bytes)) else dict(raw_output)
        )
        if isinstance(data, dict) and isinstance(data.get("findings"), list):
            cleaned = []
            has_v2 = False
            for item in data["findings"]:
                if isinstance(item, dict) and "evidence_refs" in item:
                    has_v2 = True
                    cleaned.append({k: v for k, v in item.items() if k != "evidence_refs"})
                else:
                    cleaned.append(item)
            if has_v2:
                data = {**data, "findings": cleaned}
        return ReviewOutput.model_validate(data)
    except (ValidationError, ValueError, json.JSONDecodeError) as exc:
        raise InvalidReviewOutput("invalid review output") from exc


@dataclass(frozen=True)
class DroppedCandidateRecord:
    """One candidate finding dropped during pre-publication passes (CVS §6.2)."""

    finding: ReviewFinding | ReviewFindingV2 | Mapping[str, object]
    drop_reason: DropReason
    position: int


@dataclass(frozen=True)
class RuleLineRef:
    """The ``.review/rules.md`` lines a verifier decision cites, and the revision they show."""

    revision: str
    start_line: int
    end_line: int


@dataclass(frozen=True)
class FindingVerdict:
    """What the verifier decided on one finding, and the requirements it cited."""

    status: VerificationStatus
    requirement_refs: tuple[RequirementRef, ...] = ()
    # The first cited lines of the rules file: what a GitHub comment links to (#465).
    rule_lines: RuleLineRef | None = None


class VerifiedReviewOutput(Mapping[str, object]):
    """Backend execution metadata; absent verification fields do not certify verification."""

    def __init__(
        self,
        payload: Mapping[str, object],
        *,
        dropped_findings: Sequence[DroppedCandidateRecord | Mapping[str, object]] = (),
        severity_threshold: SeverityThresholdValue | None = None,
        allowed_v2_rules: frozenset[str] | None = None,
        verify_request: dict[str, Any] | None = None,
        verify_response: dict[str, Any] | None = None,
        incomplete_paths: tuple[str, ...] = (),
        verdicts: Mapping[int, FindingVerdict] | None = None,
        change_summary: tuple[str, ...] = (),
        change_summary_error: str | None = None,
    ) -> None:
        self.incomplete_paths = incomplete_paths
        # The change summary agent's sentences, or the error code of its failed call (#316).
        # Kept beside the payload: neither is the review model's answer nor in findings_hash.
        self.change_summary = change_summary
        self.change_summary_error = change_summary_error
        # Index in ``findings`` -> the verifier's decision on it. Kept beside the payload: the
        # model's answer contract must not let a model name them.
        self.verdicts: Mapping[int, FindingVerdict] = verdicts or {}
        self._payload: dict[str, object] = dict(payload)
        self.dropped_findings = tuple(dropped_findings)
        self.severity_threshold = severity_threshold
        self.allowed_v2_rules = allowed_v2_rules
        # The llm.verify run action (R13); plain dicts, None when the verifier was bypassed.
        self.verify_request = verify_request
        self.verify_response = verify_response

    @property
    def rule_line_refs(self) -> Mapping[int, RuleLineRef]:
        """Index in ``findings`` -> the lines of the rules file its decision cites."""
        return {
            index: verdict.rule_lines
            for index, verdict in self.verdicts.items()
            if verdict.rule_lines is not None
        }

    def __getitem__(self, key: str) -> object:
        return self._payload[key]

    def __iter__(self) -> Iterator[str]:
        return iter(self._payload)

    def __len__(self) -> int:
        return len(self._payload)


def incomplete_review_paths(
    original: Sequence[ChangedFile], sent: Sequence[ChangedFile]
) -> tuple[str, ...]:
    """Compare backend-allowed patches with the exact context sent at a model boundary."""
    from app.modules.reviews.application.diff_map import is_supported_path

    shown_files = {file.path: file for file in sent}
    incomplete = []
    for file in original:
        shown = shown_files.get(file.path)
        if is_supported_path(file.path) and (
            shown is None
            or shown.lines != file.lines
            or (file.total_lines is not None and file.total_lines > len(file.lines))
            or (shown.total_lines is not None and shown.total_lines > len(shown.lines))
        ):
            incomplete.append(file.path)
    return tuple(incomplete)


class NoModelAnswer(Mapping[str, object]):
    """The backend result of a run that made no model call: a marker, never an answer.

    A snapshot-path change without analysable text (coverage none, #130 F5, or no-text
    partial, CVS §2.2), a summary-only stop (#365), or a review context overflow (Refs #461)
    is finished without the review model. It is stored as any result, but nothing is parsed,
    no ``llm.review_output`` is written, and the post-processor's backend summary is the only
    one. Optional ``incomplete_paths`` mark unreviewed files in finalized coverage. Empty
    as a mapping so downstream parsers treat it as an explicit marker rather than an answer.
    """

    def __init__(self, *, incomplete_paths: tuple[str, ...] = ()) -> None:
        self.incomplete_paths = incomplete_paths

    def __getitem__(self, key: str) -> object:
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0


def empty_review_output(
    context: FindingPostProcessingInput,
    coverage: RunCoverage,
) -> ReviewOutput:
    """Construct an empty ReviewOutput for a run that produced no model answer."""
    # Lazy import breaks circular dependency: review_output <-> findings_post_processor.py:17
    from app.modules.reviews.application.findings_post_processor import summary_from_result

    return ReviewOutput(
        findings=[],
        summary=summary_from_result(
            (),
            (),
            coverage,
            summary_reason=context.summary_reason if context.summary_only else None,
            name_summary_only=context.summary_only,
        ),
    )


def coerce_dropped_findings(
    run_id: UUID,
    raw_items: object,
) -> tuple[ProcessedFinding, ...]:
    """Validate and normalize pre-publication dropped findings into ProcessedFinding items."""
    from app.modules.reviews.application.findings_post_processor import ProcessedFinding

    if raw_items is None:
        return ()
    if not isinstance(raw_items, (list, tuple)):
        raise InvalidReviewOutput(
            f"Invalid dropped_findings for run_id={run_id}: expected sequence"
        )
    result: list[ProcessedFinding] = []
    for idx, item in enumerate(raw_items):
        if isinstance(item, DroppedCandidateRecord):
            raw_f: object = item.finding
            d_reason: object = item.drop_reason
            pos: object = item.position
        elif isinstance(item, Mapping):
            raw_f = item.get("finding")
            d_reason = item.get("drop_reason")
            pos = item.get("position", idx)
        else:
            raise InvalidReviewOutput(
                f"Invalid dropped finding entry at index {idx} for run_id={run_id}"
            )
        if not _is_drop_reason(d_reason) or not isinstance(pos, int):
            raise InvalidReviewOutput(
                f"Invalid dropped finding metadata at index {idx} for run_id={run_id}"
            )
        try:
            if isinstance(raw_f, ReviewFinding):
                f_model = raw_f
            elif isinstance(raw_f, ReviewFindingV2):
                f_clean = {k: v for k, v in raw_f.model_dump().items() if k != "evidence_refs"}
                f_model = ReviewFinding.model_validate(f_clean)
            elif isinstance(raw_f, Mapping):
                f_clean = {k: v for k, v in raw_f.items() if k != "evidence_refs"}
                f_model = ReviewFinding.model_validate(f_clean)
            else:
                raise InvalidReviewOutput(
                    f"Invalid dropped finding payload at index {idx} for run_id={run_id}"
                )
        except (ValidationError, ValueError) as exc:
            raise InvalidReviewOutput(
                f"Invalid dropped finding at index {idx} for run_id={run_id}: {exc}"
            ) from exc
        result.append(
            ProcessedFinding(
                finding=f_model,
                position=pos,
                bucket="dropped",
                drop_reason=d_reason,
            )
        )
    return tuple(result)


def parse_review_output_v2(raw_output: Mapping[str, object] | str | bytes) -> ReviewOutputV2:
    """Parse provider JSON against the v2 ReviewOutput schema with evidence_refs."""
    try:
        if isinstance(raw_output, (str, bytes)):
            return ReviewOutputV2.model_validate_json(raw_output)
        return ReviewOutputV2.model_validate(raw_output)
    except (ValidationError, ValueError, json.JSONDecodeError) as exc:
        raise InvalidReviewOutput("invalid review output v2") from exc


@dataclass(frozen=True)
class GitLabLineRangeEdge:
    """One corner of a GitLab ``line_range`` (CONTEXT §9.5): code, row kind, old line."""

    line_code: str
    is_added: bool
    old_line: int | None = None


@dataclass(frozen=True)
class GitLabLineRange:
    """Both corners of a multiline GitLab discussion ``line_range``."""

    start: GitLabLineRangeEdge
    end: GitLabLineRangeEdge


@dataclass(frozen=True)
class PublishedFinding:
    """A persisted finding ready for the provider's inline-comment adapter."""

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
    finding_id: UUID
    gitlab_old_path: str | None = None
    gitlab_old_line: int | None = None
    gitlab_line_range: GitLabLineRange | None = None
    # A deleted-file/old-side Bitbucket anchor. New-side findings use ``line``.
    bitbucket_old_line: int | None = None
    bitbucket_anchor_valid: bool = True
    # The stored GitHub link to the rules lines; only the GitHub adapter renders it (#465).
    rule_link: str | None = None


_ZERO_WIDTH_SPACE = "\u200b"
_MARKDOWN = MarkdownIt("commonmark").enable("table")
_TAG = r"<(?!https?://[^\s<>`]*>)(?=[A-Za-z/!?])"
_LIVE_RE = re.compile(
    r"(?P<url>https?://(?:(?!&(?:#|commat;))[^\s<>`()\[\]!])*)"  # "@" in a URL becomes %40
    rf"|!(?=\[)|@|&(?=#|commat;)|{_TAG}",
    re.IGNORECASE,
)
_TICKS_RE = re.compile(r"(?<!\\)\\*(`+)")
_LEADING_SLASH_RE = re.compile(r"^([ \t]*)/")
_BLOCK_PREFIX_RE = re.compile(r"^(?:[ \t>*+-]|\d+[.)])*")
_GITLAB_COLON_RE = re.compile(r":(?:\s|$)")
_BACKTICK_RUN_RE = re.compile(r"`+")


def _neutralize(text: str) -> str:
    return _LIVE_RE.sub(
        lambda match: (
            match[0].replace("@", "%40") if match["url"] else match[0] + _ZERO_WIDTH_SPACE
        ),
        text,
    )


def _neutralize_gitlab_blocks(line: str) -> str:
    """Break ``>>>`` and ``: text``: GitLab alone reads them as blocks, which end our fences."""
    return _BLOCK_PREFIX_RE.sub(
        lambda m: (
            re.sub(r">(?=>)", "> ", m[0])
            + (_ZERO_WIDTH_SPACE if _GITLAB_COLON_RE.match(line, m.end()) else "")
        ),
        line,
        count=1,
    )


def _neutralize_line(line: str) -> str:
    """Keep the code spans of one line; escape a backtick run that opens none."""
    line = _neutralize_gitlab_blocks(line)
    line = _LEADING_SLASH_RE.sub(rf"\1{_ZERO_WIDTH_SPACE}/", line)
    out: list[str] = []
    pos = 0
    while run := _TICKS_RE.search(line, pos):
        ticks, start = run[1], run.start(1)
        escaped = (start - run.start()) % 2 == 1
        end = re.search(rf"(?<!`){ticks}(?!`)", line[run.end() :])
        out.append(_neutralize(line[pos:start]))
        if escaped or end is None or "|" in line[run.end() : run.end() + end.start()]:
            out.append(ticks[0] + r"\`" * (len(ticks) - 1) if escaped else r"\`" * len(ticks))
            pos = run.end()
        else:
            pos = run.end() + end.end()
            out.append(line[start:pos])
    return "".join(out) + _neutralize(line[pos:])


def _code_lines(lines: list[str]) -> set[int]:
    tokens = _MARKDOWN.parse("\n".join(lines))
    return {i for t in tokens if t.type in {"fence", "code_block"} and t.map for i in range(*t.map)}


def _unclosed_fence(lines: list[str]) -> str | None:
    for token in _MARKDOWN.parse("\n".join(lines)):
        if token.type == "fence" and token.level == 0 and token.map:
            last = lines[token.map[1] - 1].strip(" \t")
            one_line = token.map[1] - token.map[0] == 1
            if one_line or set(last) != {token.markup[0]} or len(last) < len(token.markup):
                return token.markup
    return None


def sanitize_inline_markdown(text: str) -> str:
    """Neutralize model Markdown line-by-line without parsing fenced code blocks (#728)."""
    return "\n".join(_neutralize_line(line) for line in re.split(r"\r\n?|\n", text))


def sanitize_model_markdown(text: str) -> str:
    """Neutralize mentions, images, entities, and HTML outside code; close fences (#728)."""
    lines = re.sub(r"\r\n?", "\n", text).split("\n")
    for token in _MARKDOWN.parse("\n".join(lines)):
        if token.type == "html_block" and token.map:  # no fence is a fence inside HTML
            for i in range(*token.map):
                lines[i] = re.sub(_TAG, "<" + _ZERO_WIDTH_SPACE, lines[i])
    code = _code_lines(lines)
    lines = [line if i in code else _neutralize_line(line) for i, line in enumerate(lines)]
    fence = _unclosed_fence(lines)
    return "\n".join(lines if fence is None else [*lines, fence])


def place_model_text(text: str, indent: str = "") -> str:
    """Place a model field after a label: one line stays inline, several get their own block."""
    lines = re.split(r"\r\n?|\n", text)
    if len(lines) == 1:
        return " " + _neutralize_line(text)
    block = sanitize_model_markdown(
        "\n".join(line.expandtabs(4) if indent else line for line in lines)
    )
    return "\n\n" + "\n".join(indent + line if line else line for line in block.split("\n"))


def _suggestion_fence(suggestion: str) -> str:
    """Return a backtick fence strictly longer than any backtick run in ``suggestion`` (#728)."""
    longest = max(
        (len(match.group(0)) for match in _BACKTICK_RUN_RE.finditer(suggestion)), default=0
    )
    return "`" * max(3, longest + 1)


def _comment_prefix(title: str, body: str) -> str:
    return f"**{sanitize_inline_markdown(title)}**\n\n{sanitize_model_markdown(body)}"


def comment_body(title: str, body: str, suggestion: str | None) -> str:
    """Inline comment text shared by GitHub reviews and GitLab discussions."""
    text = _comment_prefix(title, body)
    if suggestion:
        fence = _suggestion_fence(suggestion)
        text += f"\n\n{fence}suggestion\n{suggestion}\n{fence}"
    return text


_GITLAB_MAX_MULTILINE_SUGGESTION_SPAN = 100


def gitlab_comment_body(
    title: str,
    body: str,
    suggestion: str | None,
    *,
    start_line: int | None,
    line: int,
) -> str:
    """GitLab discussion body; multiline ranges use ``suggestion:-(E-S)+0`` (§9.5)."""
    if not suggestion or start_line is None:
        return comment_body(title, body, suggestion)
    text = _comment_prefix(title, body)
    span = line - start_line
    if span > _GITLAB_MAX_MULTILINE_SUGGESTION_SPAN:
        _LOGGER.warning(
            "Dropped unrenderable suggestion: reason=suggestion_unrenderable span=%d limit=%d",
            span,
            _GITLAB_MAX_MULTILINE_SUGGESTION_SPAN,
        )
        return text
    fence = _suggestion_fence(suggestion)
    return f"{text}\n\n{fence}suggestion:-{span}+0\n{suggestion}\n{fence}"


@dataclass(frozen=True)
class ReviewPublication:
    """The durable publication payload reconstructed from one immutable run."""

    head_sha: str
    findings: tuple[PublishedFinding, ...]
    review_body: str
    idempotency_key: str = ""


@dataclass(frozen=True)
class FindingPostProcessingInput:
    """Immutable run context required to safely anchor post-processed findings."""

    diff_map: DiffMap
    # Paths with a non-null review_patch snapshot; drives Checked files only (#170 D-2).
    checked_paths: frozenset[str]
    rule_names: frozenset[str]
    repository_max_inline: int | None = None
    severity_threshold: SeverityThresholdValue = "all"
    allowed_v2_rules: frozenset[str] | None = None
    coverage: RunCoverage | None = None
    summary_only: bool = False
    # ``context.build`` reason for a summary-only run; the saved summary names it.
    summary_reason: str | None = None
    # User-visible note when optional ``context.build`` degraded due to a VCS budget limit.
    context_degradation_note: str | None = None
    # Set only for a GitHub repository: the one provider whose comments link to the rules (#465).
    github_repository_full_name: str | None = None
    # Published PR receipts loaded for cross-run dedup (INC §3.1, #321 Part 1).
    prior_inline_comments: tuple[PublishedInlineEntry, ...] = ()
    prior_body_findings: tuple[PublishedBodyEntry, ...] = ()


class ReviewOutputRepository(Protocol):
    """Transaction-owning persistence boundary for raw output and findings."""

    async def get_post_processing_input(
        self, run_id: UUID
    ) -> FindingPostProcessingInput | None: ...

    async def store_review_output(
        self,
        run_id: UUID,
        model_output: dict[str, object] | None,
        parsed: ReviewOutput,
        processed: ProcessedReviewOutput,
    ) -> ReviewPublication | None: ...

    async def mark_review_published(self, run_id: UUID) -> None: ...


class ReviewOutputUnitOfWork(UnitOfWork, Protocol):
    """The use case owns both durable transaction boundaries."""

    @property
    def reviews(self) -> ReviewOutputRepository: ...

    @property
    def blob_cache(self) -> BlobCache | None: ...


class ReviewOutputUnitOfWorkFactory(Protocol):
    """Create a fresh UoW after a provider crash or successful publication."""

    def __call__(self) -> ReviewOutputUnitOfWork: ...


class ReviewProvider(Protocol):
    """Network boundary. Implementations must use the supplied immutable SHA."""

    async def publish_review(
        self,
        *,
        commit_sha: str,
        body: str,
        findings: tuple[PublishedFinding, ...],
        idempotency_key: str,
    ) -> None: ...


class ReviewOutputHandler(Protocol):
    """What the review pipeline does with an accepted model answer."""

    async def execute(
        self,
        run_id: UUID,
        raw_output: Mapping[str, object] | str | bytes,
    ) -> bool: ...


class _PostProcessingRepository(Protocol):
    async def get_post_processing_input(
        self, run_id: UUID
    ) -> FindingPostProcessingInput | None: ...


class _PostProcessingUnitOfWork(UnitOfWork, Protocol):
    @property
    def reviews(self) -> _PostProcessingRepository: ...

    @property
    def blob_cache(self) -> BlobCache | None: ...


class _PostProcessingUnitOfWorkFactory(Protocol):
    def __call__(self) -> _PostProcessingUnitOfWork: ...


async def load_validated_review_output(
    uow_factory: _PostProcessingUnitOfWorkFactory,
    run_id: UUID,
    parsed: ReviewOutput | None,
    *,
    parser: SuggestionParser,
) -> tuple[FindingPostProcessingInput, ReviewOutput, RunCoverage] | None:
    """Load context/blobs in one session, then validate suggestions outside DB transactions."""
    from app.modules.reviews.application.run_coverage import (
        CoverageItem,
        CoverageStatus,
        RunCoverage,
    )

    try:
        async with uow_factory() as uow:
            context = await uow.reviews.get_post_processing_input(run_id)
            preloaded_blobs = (
                await preload_suggestion_blobs(
                    parsed,
                    diff_map=context.diff_map,
                    blob_cache=uow.blob_cache,
                )
                if context is not None and parsed is not None
                else {}
            )
        if context is None:
            return None
        coverage = context.coverage or RunCoverage(
            CoverageStatus.PARTIAL,
            0,
            reasons=(CoverageItem(None, "classification_unavailable"),),
        )
        if parsed is None:
            parsed = empty_review_output(context, coverage)
        validated = await validate_review_suggestions(
            parsed,
            diff_map=context.diff_map,
            preloaded_blobs=preloaded_blobs,
            parser=parser,
            run_id=run_id,
        )
    finally:
        await parser.aclose()
    return context, validated, coverage


class PublishReviewOutput:
    """Persist a validated model answer, then publish outside database transactions.

    Inline path used when the worker is given no queue output. The production queue
    path is ``StoreReviewOutput``: both append the overflow footer; only the queue
    path can add the portal run link.
    """

    def __init__(
        self,
        uow_factory: ReviewOutputUnitOfWorkFactory,
        provider: ReviewProvider,
        *,
        parser: SuggestionParser,
    ) -> None:
        self._uow_factory = uow_factory
        self._provider = provider
        self._parser = parser

    async def execute(
        self,
        run_id: UUID,
        raw_output: Mapping[str, object] | str | bytes,
        *,
        dropped_findings: object = None,
        severity_threshold: SeverityThresholdValue | None = None,
    ) -> bool:
        from app.modules.reviews.application.findings_post_processor import FindingsPostProcessor

        effective_dropped_input = (
            dropped_findings
            if dropped_findings is not None
            else (
                raw_output.dropped_findings
                if isinstance(raw_output, VerifiedReviewOutput)
                else None
            )
        )
        effective_threshold = (
            severity_threshold
            if severity_threshold is not None
            else (
                raw_output.severity_threshold
                if isinstance(raw_output, VerifiedReviewOutput)
                else None
            )
        )
        effective_v2_rules = (
            raw_output.allowed_v2_rules if isinstance(raw_output, VerifiedReviewOutput) else None
        )
        pre_dropped = coerce_dropped_findings(run_id, effective_dropped_input)
        model_answer = not isinstance(raw_output, NoModelAnswer)
        parsed = parse_review_output(raw_output) if model_answer else None
        answer = _as_json_object(raw_output) if model_answer else None

        # Anchoring and custom-rule attribution are an immutable run boundary:
        # accepting caller data here would let a model response choose its own
        # hunk lines or valid rule names.
        loaded = await load_validated_review_output(
            self._uow_factory,
            run_id,
            parsed,
            parser=self._parser,
        )
        if loaded is None:
            return False
        context, parsed, coverage = loaded
        threshold_to_use = (
            effective_threshold if effective_threshold is not None else context.severity_threshold
        )
        v2_rules_to_use = (
            effective_v2_rules if effective_v2_rules is not None else context.allowed_v2_rules
        )
        processed = FindingsPostProcessor.from_default_patterns().process(
            parsed,
            diff_map=context.diff_map,
            checked_paths=context.checked_paths,
            rule_names=context.rule_names,
            repository_max_inline=context.repository_max_inline,
            severity_threshold=threshold_to_use,
            allowed_v2_rules=v2_rules_to_use,
            pre_dropped=pre_dropped,
            apply_severity_threshold=effective_threshold is None,
            coverage=coverage,
            summary_only=context.summary_only,
            context_degradation_note=context.context_degradation_note,
            incomplete_paths=(
                raw_output.incomplete_paths
                if isinstance(raw_output, (VerifiedReviewOutput, NoModelAnswer))
                else ()
            ),
        )
        parsed = parsed.model_copy(update={"summary": processed.summary})
        from app.modules.reviews.application.findings_post_processor import (
            finalize_stored_review_body,
        )

        processed = finalize_stored_review_body(
            parsed,
            processed,
            checked_paths=context.checked_paths,
            severity_threshold=threshold_to_use,
            below_threshold=sum(
                1 for item in processed.dropped if item.drop_reason == "severity_threshold"
            ),
            run_url=None,
        )

        async with self._uow_factory() as uow:
            publication = await uow.reviews.store_review_output(run_id, answer, parsed, processed)
            if publication is None:
                return False
            await uow.commit()

        await self._provider.publish_review(
            commit_sha=publication.head_sha,
            body=publication.review_body,
            findings=publication.findings,
            idempotency_key=publication.idempotency_key,
        )
        async with self._uow_factory() as uow:
            await uow.reviews.mark_review_published(run_id)
            await uow.commit()
        return True


def _as_json_object(raw_output: Mapping[str, object] | str | bytes) -> dict[str, object]:
    """Store the exact JSON object instead of a lossy model serialization.

    Called after ``parse_review_output`` accepted the same value, so a text is already
    known to decode to one JSON object.
    """
    if isinstance(raw_output, Mapping):
        return dict(raw_output)
    decoded: dict[str, object] = json.loads(raw_output)
    return decoded


def render_review_body(summary: ReviewSummary) -> str:
    """Render the baseline body; the post-processor later appends body-only findings."""
    return "\n".join(
        (
            "## Review summary",
            "",
            f"**Main issue:**{place_model_text(summary.problem)}",
            "",
            f"**Done well:**{place_model_text(summary.done_well)}",
            "",
            f"**Effort:** {summary.effort}",
        )
    )


def _sentence_count(text: str) -> int:
    """Count terminal prose sentences while rejecting sentence fragments."""
    return len(re.findall(r"[^.!?]+[.!?](?:\s|$)", text))
