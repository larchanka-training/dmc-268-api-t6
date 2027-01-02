"""Unit tests for cross-run finding identity and Pass 6b dedup (#321 Part 1)."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest

from app.modules.reviews.application.check_runs import (
    CheckRunReport,
    CheckRunTarget,
    check_run_view,
)
from app.modules.reviews.application.diff_map import (
    ChangeType,
    DiffFile,
    DiffHunk,
    DiffMap,
    DiffRow,
    PatchState,
    RowKind,
    VcsProviderName,
)
from app.modules.reviews.application.finding_identity import (
    PublishedBodyEntry,
    PublishedInlineEntry,
    anchor_code_hash_from_hunks,
    compute_finding_fingerprint,
    normalize_anchor_code,
    normalize_claim,
)
from app.modules.reviews.application.findings_post_processor import (
    FindingsPostProcessor,
    ProcessedFinding,
    ProcessedReviewOutput,
)
from app.modules.reviews.application.review_output import ReviewFinding, ReviewOutput, ReviewSummary
from app.modules.reviews.application.run_coverage import CoverageStatus, RunCoverage

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
REPO_ID = UUID("00000000-0000-0000-0000-000000000321")
COMMENT_ID = UUID("00000000-0000-0000-0000-00000000c001")


def _diff_map(*, line: int = 10, code: str = "    return eval(user_input)") -> DiffMap:
    return DiffMap(
        schema_version=1,
        parser_version="v1",
        provider=VcsProviderName.GITHUB,
        repository_id=REPO_ID,
        code_change_number=7,
        policy_base_sha="a" * 40,
        head_sha="b" * 40,
        diff_old_sha="a" * 40,
        file_list_complete=True,
        incomplete_reasons=(),
        files=(
            DiffFile(
                file_id="f1",
                old_path="app/auth.py",
                new_path="app/auth.py",
                provider_old_path="app/auth.py",
                provider_new_path="app/auth.py",
                change_type=ChangeType.MODIFIED,
                blob_sha="c" * 40,
                additions=2,
                deletions=0,
                patch_state=PatchState.COMPLETE,
                patch_digest="d" * 64,
                omission_reason=None,
                hunks=(
                    DiffHunk(
                        hunk_id="h1",
                        old_start=max(1, line - 1),
                        old_count=2,
                        new_start=line,
                        new_count=2,
                        complete=True,
                        rows=(
                            DiffRow("r1", RowKind.ADDED, None, line, code, 0, line),
                            DiffRow(
                                "r2",
                                RowKind.ADDED,
                                None,
                                line + 1,
                                "    return safe()",
                                0,
                                line + 1,
                            ),
                        ),
                    ),
                ),
            ),
        ),
        digest="e" * 64,
    )


def _output(*findings: ReviewFinding) -> ReviewOutput:
    return ReviewOutput(
        findings=list(findings),
        summary=ReviewSummary(problem="Problem.", done_well="Done.", effort="medium"),
    )


def _inline_finding(
    *,
    line: int = 10,
    title: str = "Небезопасный eval()!",
    severity: str = "high",
    confidence: float = 0.9,
) -> ReviewFinding:
    return ReviewFinding(
        path="app/auth.py",
        line=line,
        start_line=None,
        severity=severity,  # type: ignore[arg-type]
        confidence=confidence,
        category="security",
        title=title,
        body="Avoid eval on untrusted input.",
        suggestion=None,
        rule_name=".review/rules.md",
    )


def test_normalize_anchor_code_keeps_indentation_and_trims_blanks() -> None:
    assert normalize_anchor_code(["", "  if ok:  \r\n", "    return 1\t\r", ""]) == (
        "  if ok:\n    return 1"
    )
    assert normalize_claim("Небезопасный eval()!") == "небезопасный eval"


def test_shifted_inline_duplicate_is_suppressed_without_burning_cap_or_dropping_verdict() -> None:
    dm1 = _diff_map(line=10)
    h = anchor_code_hash_from_hunks(dm1, "app/auth.py", 10, None)
    assert h is not None
    fp = compute_finding_fingerprint(
        file_path="app/auth.py",
        side="RIGHT",
        category="security",
        rule_name=".review/rules.md",
        anchor_code_hash=h,
        normalized_claim=normalize_claim("Небезопасный eval()!"),
        occurrence_index=0,
    )
    prior_inline = PublishedInlineEntry(
        comment_id=COMMENT_ID,
        finding_fingerprint=fp,
        file_path="app/auth.py",
        side="RIGHT",
        rule_name=".review/rules.md",
        line_start=10,
        line_end=None,
        occurrence_index=0,
        anchor_code_hash=h,
        title="Небезопасный eval()!",
        category="security",
        severity="high",
        thread_status="ACTIVE",
        created_at=NOW,
    )
    # Run 2 shifts the exact same line from 10 to 25 and adds a second unique finding at line 26.
    dm2 = _diff_map(line=25)
    processor = FindingsPostProcessor.from_default_patterns().with_prior_receipts(
        inline=(prior_inline,)
    )
    out = processor.process(
        _output(
            _inline_finding(line=25),
            _inline_finding(line=26, title="Unused safe call", severity="medium"),
        ),
        diff_map=dm2,
        checked_paths=frozenset({"app/auth.py"}),
        rule_names=frozenset({".review/rules.md"}),
        allowed_v2_rules=frozenset({".review/rules.md"}),
        repository_max_inline=1,
        coverage=RunCoverage(CoverageStatus.COMPLETE, 1, head_sha="b" * 40),
    )
    # Suppressed dupe does not consume the cap=1 slot, so the new finding gets inline.
    assert [item.finding.title for item in out.inline] == ["Unused safe call"]
    assert len(out.suppressed) == 1
    assert out.suppressed[0].linked_comment_id == COMMENT_ID
    assert out.suppressed[0].publication_action == "suppressed_duplicate"
    assert out.suppressed[0].drop_reason is None
    # Verdict & risk summary still reflect the suppressed high-severity defect.
    assert (
        "blocking" in out.review_body.lower()
        or "critical" in out.review_body.lower()
        or ("Подтверждено замечаний: 2" in out.summary.problem if out.summary else False)
    )


def test_resolved_by_bot_and_not_found_threads_allow_republication() -> None:
    dm = _diff_map(line=10)
    h = anchor_code_hash_from_hunks(dm, "app/auth.py", 10, None)
    for status in ("RESOLVED_BY_BOT", "NOT_FOUND"):
        prior = PublishedInlineEntry(
            comment_id=uuid4(),
            finding_fingerprint=None,
            file_path="app/auth.py",
            side="RIGHT",
            rule_name=".review/rules.md",
            line_start=10,
            line_end=None,
            occurrence_index=0,
            anchor_code_hash=h,
            title="Небезопасный eval()!",
            category="security",
            severity="high",
            thread_status=status,
            created_at=NOW,
        )
        out = (
            FindingsPostProcessor.from_default_patterns()
            .with_prior_receipts(inline=(prior,))
            .process(
                _output(_inline_finding(line=10)),
                diff_map=dm,
                checked_paths=frozenset({"app/auth.py"}),
                rule_names=frozenset({".review/rules.md"}),
                coverage=RunCoverage(CoverageStatus.COMPLETE, 1, head_sha="b" * 40),
            )
        )
        assert len(out.inline) == 1
        assert out.suppressed == ()


def test_body_only_duplicate_is_omitted_from_review_body_and_check_run_shows_count() -> None:
    dm = _diff_map(line=10)
    prior_body = PublishedBodyEntry(
        finding_id=uuid4(),
        finding_fingerprint=None,
        file_path="app/auth.py",
        side="RIGHT",
        rule_name=".review/rules.md",
        line_start=10,
        line_end=None,
        occurrence_index=0,
        anchor_code_hash=anchor_code_hash_from_hunks(dm, "app/auth.py", 10, None),
        title="Low confidence finding",
        category="security",
        severity="high",
    )
    out = (
        FindingsPostProcessor.from_default_patterns()
        .with_prior_receipts(body=(prior_body,))
        .process(
            _output(_inline_finding(line=10, title="Low confidence finding", confidence=0.3)),
            diff_map=dm,
            checked_paths=frozenset({"app/auth.py"}),
            rule_names=frozenset({".review/rules.md"}),
            allowed_v2_rules=frozenset({".review/rules.md"}),
            coverage=RunCoverage(CoverageStatus.COMPLETE, 1, head_sha="b" * 40),
        )
    )
    assert out.inline == ()
    assert out.body_only == ()
    assert len(out.suppressed) == 1
    assert out.suppressed[0].linked_comment_id is None
    assert "## Additional findings" not in out.review_body
    assert "**Risk summary:** critical: 0, high: 1" in out.review_body

    view = check_run_view(
        CheckRunReport(
            CheckRunTarget(1, "o/r", "b" * 40, uuid4()),
            "succeeded",
            1,
            verdict="blocking",
            severity_counts={"high": 1},
            inline_count=0,
            body_count=0,
            suppressed_count=1,
        )
    )
    assert "подавлено дубликатов: 1" in view.summary


def _prior_inline(item: ProcessedFinding) -> PublishedInlineEntry:
    return PublishedInlineEntry(
        comment_id=COMMENT_ID,
        finding_fingerprint=item.finding_fingerprint,
        file_path=item.finding.path,
        side="RIGHT",
        rule_name=item.finding.rule_name,
        line_start=item.finding.line,
        line_end=None,
        occurrence_index=item.occurrence_index,
        anchor_code_hash=item.anchor_code_hash,
        title=item.finding.title,
        category=item.finding.category,
        severity=item.finding.severity,
        thread_status="ACTIVE",
        created_at=NOW,
    )


def _prior_body(item: ProcessedFinding) -> PublishedBodyEntry:
    return PublishedBodyEntry(
        finding_id=uuid4(),
        finding_fingerprint=item.finding_fingerprint,
        file_path=item.finding.path,
        side="RIGHT",
        rule_name=item.finding.rule_name,
        line_start=item.finding.line,
        line_end=None,
        occurrence_index=item.occurrence_index,
        anchor_code_hash=item.anchor_code_hash,
        title=item.finding.title,
        category=item.finding.category,
        severity=item.finding.severity,
    )


def _process(
    finding: ReviewFinding, diff_map: DiffMap, previous: ProcessedReviewOutput | None = None
) -> ProcessedReviewOutput:
    return (
        FindingsPostProcessor.from_default_patterns()
        .with_prior_receipts(
            inline=[_prior_inline(item) for item in previous.inline] if previous else (),
            body=[_prior_body(item) for item in previous.body_only] if previous else (),
        )
        .process(
            _output(finding),
            diff_map=diff_map,
            checked_paths=frozenset({"app/auth.py"}),
            rule_names=frozenset({".review/rules.md"}),
            allowed_v2_rules=frozenset({".review/rules.md"}),
            coverage=RunCoverage(CoverageStatus.COMPLETE, 1, head_sha="b" * 40),
        )
    )


@pytest.mark.parametrize(("first", "second"), [(0.7, 0.55), (0.55, 0.7)])
def test_confidence_around_the_threshold_does_not_repeat_a_finding(
    first: float, second: float
) -> None:
    """0.6 decides between a comment and the body, not whether it is the same finding."""
    diff_map = _diff_map()
    previous = _process(_inline_finding(confidence=first), diff_map)
    out = _process(_inline_finding(confidence=second), diff_map, previous)
    assert (out.inline, out.body_only) == ((), ())
    assert len(out.suppressed) == 1


def test_body_finding_on_other_code_is_new() -> None:
    previous = _process(_inline_finding(confidence=0.5), _diff_map())
    fixed = _diff_map(line=90, code="    return exec(other_input)")
    out = _process(_inline_finding(line=90, confidence=0.5), fixed, previous)
    assert [item.finding.line for item in out.body_only] == [90]
