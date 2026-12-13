"""Summary-only runs finish with no model call (#313, plan D-6).

``ExecuteReviewRun`` is the worker entry after claim. Conventions are a cache miss:
the generator records ``llm.call`` and ``llm.repo_conventions`` when that miss reaches
the model. The review model records ``llm.call`` and ``llm.review_output``, and the
verifier records ``llm.call`` and ``llm.verify``, if those paths run.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Self
from uuid import UUID

import pytest

from app.modules.reviews.application.check_runs import (
    CheckRunReport,
    CheckRunTarget,
    CheckRunView,
    RunProviderCheckpoint,
    check_run_view,
    summary_only_line,
)
from app.modules.reviews.application.conventions import (
    ActiveConventionsPrompt,
    CachedConventions,
    ConventionsFile,
    ConventionsRequest,
    GeneratedConventions,
    GenerateRepoConventions,
    PolicyFilteredConventionsSource,
    RepositoryFile,
    RepositorySnapshot,
)
from app.modules.reviews.application.diff_anchor import AnchorRejection, resolve_anchor
from app.modules.reviews.application.diff_map import VcsProviderName, build_diff_map
from app.modules.reviews.application.execute_review import ExecuteReviewRun, ReviewPromptInput
from app.modules.reviews.application.findings_post_processor import (
    FindingsPostProcessor,
    summary_from_result,
)
from app.modules.reviews.application.get_run_diff import DiffSnapshot, review_files_from_snapshots
from app.modules.reviews.application.handle_review_run import ClaimedAttempt, DeliveryOutcome
from app.modules.reviews.application.policy_snapshot import CallManifest
from app.modules.reviews.application.prepare_policy_snapshot import PreparePolicySnapshot
from app.modules.reviews.application.process_run import (
    ReviewRunProcessor,
    RunConventionsInput,
    RunVcsInput,
)
from app.modules.reviews.application.prompt_budget import (
    LegacyTokenCounter,
    verify_provenance_pre_send_guard,
)
from app.modules.reviews.application.prompt_builder import (
    PromptBuilder,
    PullRequestMeta,
    RepoConventions,
    ReviewContext,
    file_block_id,
)
from app.modules.reviews.application.reflection_pass import (
    ReflectionPass,
    VerificationInvalidOutputError,
)
from app.modules.reviews.application.review_context import BuildReviewContext
from app.modules.reviews.application.review_context_stage import (
    ReviewContextStage,
)
from app.modules.reviews.application.review_output import (
    EvidenceRef,
    NoModelAnswer,
    ReviewFinding,
    ReviewFindingV2,
    ReviewOutput,
    ReviewSummary,
    validate_v2_attribution,
    validate_v2_coordinates,
)
from app.modules.reviews.application.run_coverage import CoverageItem, CoverageStatus, RunCoverage
from app.modules.reviews.application.run_failures import RunSkipped
from app.modules.reviews.application.vcs_diff import (
    OmissionReason,
    PullRequestLocator,
    VcsFile,
    VcsPullRequest,
)
from tests.execute_review_fakes import _AcceptingCheckpointPublisher
from tests.test_prepare_policy_snapshot import Store, Uow
from tests.test_review_context_stage import (
    _BASE,
    _HEAD,
    _LOCATOR,
    _RUN,
    _SOURCE,
    Parser,
    Policy,
    Repository,
    Trace,
    Vcs,
    _checkpoint,
    _mark_summary_only_rows,
)
from tests.test_review_path import _store
from tests.test_review_run_worker import RUN as _WORKER_RUN
from tests.test_review_run_worker import CheckRuns, FakeRun, handler
from tests.trigger_uow import processing_uow

_CODE_CHANGE = UUID(int=5)
_REPOSITORY = UUID(int=1)
_TEXT_BLOB = "d" * 40
_PNG_BLOB = "9" * 40
_PNG = b"\x89PNG\r\n\x1a\n"
_MODEL_TOOLS = frozenset({"llm.call", "llm.repo_conventions", "llm.review_output", "llm.verify"})
_PATTERNS = ("Pattern one.", "Pattern two.", "Pattern three.")
# PIPELINE_SPEC §7, copied here so a wrong production sentence fails the test.
_DIFF_TOO_LARGE = "Построчное AI-ревью не выполнено: превышен лимит diff"
_DIFF_INVENTORY_INCOMPLETE = "Построчное AI-ревью не выполнено: список изменённых файлов неполон"
_NO_REVIEWABLE_FILES = "Построчное AI-ревью не выполнено: нет проверяемых файлов"
_SENTENCES = {
    "diff_too_large": _DIFF_TOO_LARGE,
    "diff_inventory_incomplete": _DIFF_INVENTORY_INCOMPLETE,
    "no_reviewable_files": _NO_REVIEWABLE_FILES,
}
_RECOMMENDATIONS = (
    "Recommendation one (from: standard/correctness)",
    "Recommendation two (from: standard/correctness)",
    "Recommendation three (from: standard/correctness)",
    "Recommendation four (from: standard/correctness)",
    "Recommendation five (from: standard/correctness)",
)


def _added_patch(lines: int) -> str:
    """A complete added-file patch of exactly ``lines`` lines, matching the VCS counters."""
    body = "".join(f"+x{number}\n" for number in range(lines))
    return f"@@ -0,0 +1,{lines} @@\n{body}"


def _text(lines: int) -> VcsFile:
    """One allowed text file whose VCS counters are ``lines`` added lines."""
    return VcsFile("src/app.py", "added", _TEXT_BLOB, None, lines, 0, lines, _added_patch(lines))


def _missing(lines: int, patch: str | None = None) -> VcsFile:
    """One allowed text file with ``lines`` changed lines and no usable patch hunk."""
    return VcsFile("src/note.txt", "modified", _TEXT_BLOB, None, lines, 0, lines, patch)


@dataclass
class GitHub(Vcs):
    files: tuple[VcsFile, ...] = ()
    blobs: dict[str, bytes] = field(default_factory=dict)

    async def get_diff(
        self, pull_request: VcsPullRequest, *, checkpoint: RunProviderCheckpoint
    ) -> tuple[VcsFile, ...]:
        await checkpoint()
        return self.files

    async def get_blob(
        self, locator: object, sha: str, *, checkpoint: RunProviderCheckpoint
    ) -> bytes:
        await checkpoint()
        return self.blobs[sha]


@dataclass
class Runs:
    """One run: the processor stores the fetcher's snapshot and the stage reads it back."""

    stored: list[DiffSnapshot] | None = None
    version: str = "v2"

    async def get_run_diff_input(self, run_id: UUID) -> None:
        raise AssertionError("the VCS path reads the run locator")

    async def get_run_vcs_input(self, run_id: UUID) -> RunVcsInput:
        return RunVcsInput(_CODE_CHANGE, _REPOSITORY, _HEAD, _BASE, _LOCATOR)

    async def get_run_snapshots(self, run_id: UUID) -> list[DiffSnapshot] | None:
        return self.stored

    async def store_diff_snapshots(
        self, run_id: UUID, code_change_id: UUID, head_sha: str, snapshots: list[DiffSnapshot]
    ) -> list[DiffSnapshot]:
        self.stored = snapshots
        return snapshots

    async def get_run_conventions_input(self, run_id: UUID) -> RunConventionsInput:
        pinned = None
        if self.version == "v5":
            # The snapshot from ``_store("v5")`` names this conventions prompt.
            pinned = ActiveConventionsPrompt(UUID(int=43), "conventions")
        return RunConventionsInput(
            _REPOSITORY,
            ActiveConventionsPrompt(UUID(int=7), "conventions"),
            pinned_conventions_prompt=pinned,
        )


class ConventionsSource:
    async def fetch_agents_md(self, repository_id: UUID) -> RepositorySnapshot:
        return RepositorySnapshot(content=None, sha=None)

    async def fetch_tree(self, repository_id: UUID) -> tuple[RepositoryFile, ...]:
        return (RepositoryFile("src/app.py", len(_SOURCE)),)

    async def fetch_files(
        self, repository_id: UUID, paths: tuple[str, ...]
    ) -> tuple[RepositoryFile, ...]:
        return tuple(
            RepositoryFile(path, len(_SOURCE), _SOURCE) for path in paths if path == "src/app.py"
        )


class ConventionsStore:
    """A cache miss: nothing is stored, so the generator must call the model."""

    def __init__(self, trace: Trace) -> None:
        self._trace = trace

    async def get(
        self,
        repository_id: UUID,
        agents_md_sha: str | None,
        prompt_version_id: UUID,
        policy_key: str | None = None,
    ) -> CachedConventions | None:
        return None

    async def save_and_record_trace(
        self,
        run_id: UUID,
        conventions: CachedConventions,
        trace_files: tuple[ConventionsFile, ...],
    ) -> CachedConventions:
        await _note(self._trace, "llm.repo_conventions", {})
        return conventions


@dataclass
class ConventionsUow:
    conventions: ConventionsStore

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


@dataclass
class ConventionsModel:
    trace: Trace

    async def draft_conventions(self, *, request: ConventionsRequest) -> dict[str, object]:
        await _note(self.trace, "llm.call", {"operation": "conventions"})
        return {
            "files": [{"path": path, "relevance": "Changed."} for path in request.traced_files],
            "key_patterns": list(_PATTERNS),
            "recommendations": list(_RECOMMENDATIONS),
        }


@dataclass
class Prompts:
    runs: Runs

    async def get_review_prompt_input(
        self, run_id: UUID, conventions: GeneratedConventions
    ) -> ReviewPromptInput:
        assert self.runs.stored is not None
        changed, omitted = review_files_from_snapshots(self.runs.stored)
        return ReviewPromptInput(
            system="system",
            rules=(),
            agents_md=conventions.agents_md,
            conventions=RepoConventions(
                conventions.conventions.key_patterns, conventions.conventions.recommendations
            ),
            changed_files=changed,
            omitted_files=omitted,
        )


@dataclass
class Model:
    trace: Trace
    files_changed: int
    findings: tuple[dict[str, Any], ...] = ()

    async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
        return PullRequestMeta(
            "t", None, "octo", "f", "main", (), self.files_changed, 0, 0, False, False
        )

    async def draft_review(self, *, context: ReviewContext) -> dict[str, object]:
        await _note(self.trace, "llm.call", {"operation": "review"})
        await _note(self.trace, "llm.review_output", {})
        if self.findings:
            return {
                "findings": list(self.findings),
                "summary": {
                    "problem": "One issue found.",
                    "done_well": "Good structure.",
                    "effort": "small",
                },
            }
        return {"findings": []}


class Verifier:
    def __init__(
        self,
        trace: Trace,
        *,
        evidence_block_id: str = file_block_id("src/note.txt"),
        evidence_lines: tuple[int, int] = (1, 1),
    ) -> None:
        self._trace = trace
        self._evidence_block_id = evidence_block_id
        self._evidence_lines = evidence_lines

    def max_prompt_tokens(self) -> int:
        return 100_000

    async def verify(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        manifest: CallManifest,
        context: ReviewContext,
        **_: object,
    ) -> dict[str, Any]:
        await _note(
            self._trace,
            "llm.call",
            {
                "operation": "verify",
                "stage": manifest.stage,
                "prompt": bool(system_prompt and user_prompt),
                "files": len(context.changed_files),
            },
        )
        await _note(self._trace, "llm.verify", {})
        cids = re.findall(r'candidate_id="([^"]+)"', user_prompt)
        start_line, end_line = self._evidence_lines
        return {
            "decisions": [
                {
                    "candidate_id": cid,
                    "status": "supported",
                    "reason": "Verified against hunk lines.",
                    "evidence_refs": [
                        {
                            "block_id": self._evidence_block_id,
                            "start_line": start_line,
                            "end_line": end_line,
                        }
                    ],
                    "requirement_refs": [],
                }
                for cid in cids
            ]
        }


class DiffFlag:
    """The context.build payload write also marks the run's diff rows summary-only."""

    def __init__(self, runs: Runs) -> None:
        self._runs = runs

    async def save_context_payload(self, run_id: UUID, summary: dict[str, Any]) -> None:
        return None

    async def save_summary_only_stop(
        self,
        run_id: UUID,
        summarize: Callable[[list[DiffSnapshot]], dict[str, Any]],
    ) -> dict[str, Any]:
        if self._runs.stored is None:
            raise AssertionError("the summary-only stop reloads stored rows")
        self._runs.stored = _mark_summary_only_rows(self._runs.stored)
        return summarize(self._runs.stored)

    async def save_without_text_payload(
        self,
        run_id: UUID,
        summarize: Callable[[list[DiffSnapshot]], dict[str, Any]],
    ) -> dict[str, Any]:
        if self._runs.stored is None:
            raise AssertionError("the no-text path reloads stored rows")
        self._runs.stored = [replace(row, review_patch=None) for row in self._runs.stored]
        return summarize(self._runs.stored)


@dataclass
class Publisher(_AcceptingCheckpointPublisher):
    published: list[object] = field(default_factory=list)

    async def execute(self, run_id: UUID, model_output: object) -> bool:
        self.published.append(model_output)
        return True


@dataclass
class Outcome:
    result: bool | None
    skipped: RunSkipped | None
    trace: Trace
    stored: list[DiffSnapshot]
    published: list[object]
    check_run: CheckRunView | None = None


def _run(
    files: tuple[VcsFile, ...],
    *,
    files_changed: int,
    blobs: dict[str, bytes] | None = None,
    attempts: int = 1,
    record_check_run: bool = False,
    version: str = "v2",
    model_findings: tuple[dict[str, Any], ...] = (),
    verifier_lines: tuple[int, int] = (1, 1),
) -> Outcome:
    trace = Trace()
    runs = Runs(version=version)
    github = GitHub(
        files_changed=files_changed,
        files=files,
        blobs={_TEXT_BLOB: _SOURCE.encode(), **(blobs or {})},
    )
    store = Store() if version == "v2" else _store(version)
    if model_findings and store.pins is not None:
        from hashlib import sha256
        from importlib.resources import files as package_files

        bindings = store.pins.prompt_bindings
        verifier_ver = bindings.verifier_version or "v2"
        verifier_raw = (
            package_files("review.prompts")
            .joinpath(f"review.verifier.{verifier_ver}.md")
            .read_text(encoding="utf-8")
        )
        store.pins = replace(
            store.pins,
            prompt_bindings=replace(
                bindings,
                verifier_checksum=sha256(verifier_raw.encode("utf-8")).hexdigest(),
            ),
        )
    stage = ReviewContextStage(
        checkpoint=_checkpoint,
        runs=runs,
        vcs=github,
        merge_base=github,
        prepare_policy=PreparePolicySnapshot(
            uow_factory=lambda: Uow(store),
            source_factory=lambda pins: Policy(),
        ),
        context_builder=lambda run: BuildReviewContext(
            source=Repository(), parser=Parser(), counter=LegacyTokenCounter()
        ),
        trace=trace,
        payloads=DiffFlag(runs),
    )

    processor = ReviewRunProcessor(
        runs,
        None,
        conventions=GenerateRepoConventions(
            PolicyFilteredConventionsSource(ConventionsSource(), stage.excluded),
            ConventionsModel(trace),
            lambda: ConventionsUow(ConventionsStore(trace)),
        ),
        vcs_provider=github,
        trace=trace,
        uow_factory=processing_uow(runs),
        context_stage=stage,
    )
    publisher = Publisher()
    pipeline = ExecuteReviewRun(
        processor,
        Prompts(runs),
        Model(trace, files_changed, findings=model_findings),
        publisher,
        context_filter=stage,
        reflection_pass=ReflectionPass(Verifier(trace, evidence_lines=verifier_lines)),
    )
    if record_check_run:
        recorded = FakeRun()
        gateway = CheckRuns()

        async def attempt(claimed: ClaimedAttempt) -> bool:
            return await pipeline.execute(claimed.run_id)

        delivery = asyncio.run(handler(recorded, attempt, check_runs=gateway).execute(_WORKER_RUN))
        assert delivery is DeliveryOutcome.ACK
        assert runs.stored is not None
        recorded_skip = (
            RunSkipped(recorded.error_code)
            if recorded.state == "skipped" and recorded.error_code is not None
            else None
        )
        return Outcome(
            None,
            recorded_skip,
            trace,
            runs.stored,
            publisher.published,
            gateway.views[-1] if gateway.views else None,
        )
    skipped: RunSkipped | None = None
    result: bool | None = None
    for _ in range(attempts):
        try:
            result = asyncio.run(pipeline.execute(_RUN))
            skipped = None
        except RunSkipped as exc:
            skipped = exc
            result = None
    assert runs.stored is not None
    return Outcome(result, skipped, trace, runs.stored, publisher.published)


async def _note(trace: Trace, tool: str, request: dict[str, Any]) -> None:
    await trace.record(_RUN, tool, request, {}, datetime.now(UTC), 0)


def _context(trace: Trace) -> dict[str, Any]:
    builds = [response for tool, _, response in trace.steps if tool == "context.build"]
    assert len(builds) == 1
    assert isinstance(builds[0], dict)
    return builds[0]


def _calls(trace: Trace) -> list[dict[str, Any]]:
    return [request for tool, request, _ in trace.steps if tool == "llm.call"]


def _model_tools(trace: Trace) -> list[str]:
    return [tool for tool, _, _ in trace.steps if tool in _MODEL_TOOLS]


def _assert_no_model_call(trace: Trace) -> None:
    tools = _model_tools(trace)
    operations = [str(call.get("operation")) for call in _calls(trace)]
    assert tools == [], f"model call {operations} via {tools}"


def _assert_named_summary(reason: str) -> None:
    sentence = _SENTENCES[reason]
    summary = summary_from_result(
        (),
        (),
        RunCoverage(
            CoverageStatus.PARTIAL,
            0,
            reasons=(CoverageItem("src/app.py", "missing_patch"),),
        ),
        summary_reason=reason,
        name_summary_only=True,
    )
    assert summary.problem == f"{sentence}."
    assert summary.effort == "none"
    view = check_run_view(
        CheckRunReport(
            CheckRunTarget(1, "o/r", _HEAD, _RUN),
            "succeeded",
            1,
            verdict=None,
            inline_count=0,
            body_count=0,
            summary_only=True,
            summary_reason=reason,
            coverage_status="partial",
            saved_summary={
                "problem": summary.problem,
                "done_well": summary.done_well,
                "effort": summary.effort,
            },
            run_url="https://app.example/runs/1",
        )
    )
    assert view.title == "AI-ревью: только сводка"
    assert view.conclusion == "neutral"
    assert view.summary == (
        f"{sentence}\n{sentence}.\n{summary.done_well}\n\nhttps://app.example/runs/1"
    )
    assert "PR слишком большой" not in view.summary


def _assert_published_without_a_model(published: list[object]) -> None:
    assert len(published) == 1
    assert isinstance(published[0], NoModelAnswer)


def _assert_summary_only_trace(trace: Trace) -> None:
    assert [tool for tool, _, _ in trace.steps] == [
        "policy.load",
        "vcs.fetch_diff",
        "context.build",
    ]
    assert _context(trace).get("summary_only_stop") is True


@pytest.mark.parametrize("file", [_text(3_001), _missing(3_001)], ids=["text", "missing-patch"])
@pytest.mark.parametrize("version", ["v2", "v5"])
def test_three_thousand_one_allowed_lines_make_no_model_call(version: str, file: VcsFile) -> None:
    # A missing patch still counts its lines (CVS §2.3): over the limit it is not no-text partial.
    outcome = _run((file,), files_changed=1, version=version)
    build = _context(outcome.trace)

    assert outcome.skipped is None
    assert outcome.result is True
    assert build["diff"]["file_list_complete"] is True
    assert build["status"] == "summary_only"
    assert build["reason"] == "diff_too_large"
    assert build["coverage"]["status"] == "partial"
    assert build["coverage"]["reviewed_files"] == 0
    assert outcome.stored and all(row.summary_only for row in outcome.stored)
    _assert_summary_only_trace(outcome.trace)
    _assert_no_model_call(outcome.trace)
    _assert_published_without_a_model(outcome.published)
    _assert_named_summary("diff_too_large")


@pytest.mark.parametrize("version", ["v2", "v5"])
@pytest.mark.parametrize(
    ("files", "files_changed", "expected_stored_summary_only"),
    [
        ((_text(1),), 2, [True]),
        ((), 1, []),
    ],
)
def test_incomplete_file_list_is_summary_only_without_a_model_call(
    version: str,
    files: tuple[VcsFile, ...],
    files_changed: int,
    expected_stored_summary_only: list[bool],
) -> None:
    outcome = _run(files, files_changed=files_changed, version=version)
    build = _context(outcome.trace)

    assert outcome.skipped is None
    assert outcome.result is True
    assert build["diff"]["file_list_complete"] is False
    assert build["status"] == "summary_only"
    assert build["reason"] == "diff_inventory_incomplete"
    assert build["coverage"]["status"] == "partial"
    assert build["coverage"]["reviewed_files"] == 0
    assert [row.summary_only for row in outcome.stored] == expected_stored_summary_only
    assert [
        row.review_patch is None and bool(row.patch) for row in outcome.stored
    ] == expected_stored_summary_only
    _assert_summary_only_trace(outcome.trace)
    _assert_no_model_call(outcome.trace)
    _assert_published_without_a_model(outcome.published)
    _assert_named_summary("diff_inventory_incomplete")


def test_incomplete_file_list_wins_over_the_line_threshold() -> None:
    outcome = _run((_text(3_001),), files_changed=2)
    build = _context(outcome.trace)

    assert outcome.skipped is None
    assert outcome.result is True
    assert build["diff"]["file_list_complete"] is False
    assert outcome.stored and all(row.summary_only for row in outcome.stored)
    assert build["status"] == "summary_only"
    assert build["reason"] == "diff_inventory_incomplete"
    _assert_summary_only_trace(outcome.trace)
    _assert_no_model_call(outcome.trace)
    _assert_published_without_a_model(outcome.published)
    _assert_named_summary("diff_inventory_incomplete")


@pytest.mark.parametrize("version", ["v2", "v5"])
def test_lock_binary_and_generated_files_are_skipped_without_a_model_call(version: str) -> None:
    files = (
        VcsFile(
            "package-lock.json",
            "modified",
            None,
            None,
            4,
            0,
            4,
            "@@ -1 +1 @@\n-a\n+b",
        ),
        VcsFile("assets/logo.png", "modified", _PNG_BLOB, None, 0, 0, 0, None),
        VcsFile("dist/app.min.js", "modified", None, None, 2, 0, 2, "@@ -1 +1 @@\n-a\n+b"),
    )
    outcome = _run(
        files, files_changed=3, blobs={_PNG_BLOB: _PNG}, record_check_run=True, version=version
    )
    build = _context(outcome.trace)

    assert outcome.skipped is not None
    assert outcome.skipped.reason == "all_changes_ignored"
    assert outcome.result is None
    assert build["status"] == "all_changes_ignored"
    assert build["reason"] == "all_changes_ignored"
    assert {row.filename: row.omission_reason for row in outcome.stored} == {
        "package-lock.json": "generated",
        "assets/logo.png": "binary",
        "dist/app.min.js": "generated",
    }
    _assert_no_model_call(outcome.trace)
    assert outcome.check_run is not None
    assert outcome.check_run.conclusion == "skipped"
    assert outcome.check_run.title == "AI-ревью пропущено"


def test_exactly_three_thousand_allowed_lines_still_calls_the_review_model() -> None:
    outcome = _run((_text(3_000),), files_changed=1)
    build = _context(outcome.trace)

    assert outcome.skipped is None
    assert outcome.result is True
    assert build["status"] == "review"
    assert build["reason"] is None
    assert build["diff"]["file_list_complete"] is True
    assert any(call.get("operation") == "review" for call in _calls(outcome.trace))


def _too_large(lines: int) -> VcsFile:
    """One technical-skip ``too_large`` file whose raw VCS counters exceed the threshold."""
    return VcsFile(
        "data/large.txt",
        "modified",
        _TEXT_BLOB,
        None,
        lines,
        0,
        lines,
        None,
        omission_reason=OmissionReason.TOO_LARGE,
    )


def test_too_large_next_to_allowed_code_reviews_allowed_lines_with_partial_coverage() -> None:
    outcome = _run((_too_large(20_001), _text(1)), files_changed=2, version="v5")
    build = _context(outcome.trace)

    assert outcome.skipped is None
    assert outcome.result is True
    assert build["status"] == "review"
    assert build["reason"] is None
    assert build["coverage"]["status"] == "partial"
    assert build["coverage"]["reason_counts"] == {"too_large": 1}
    assert build["coverage"]["reviewed_files"] == 1
    assert any(call.get("operation") == "review" for call in _calls(outcome.trace))


def test_too_large_only_over_threshold_is_not_diff_too_large() -> None:
    outcome = _run((_too_large(20_001),), files_changed=1, version="v5")
    build = _context(outcome.trace)

    assert outcome.skipped is None
    assert outcome.result is True
    assert build["status"] == "no_reviewable_text"
    assert build["reason"] == "no_reviewable_text"
    assert build["coverage"]["status"] == "none"
    assert build["coverage"]["reason_counts"] == {"too_large": 1}
    _assert_no_model_call(outcome.trace)


@pytest.mark.parametrize(
    "uncounted",
    [
        pytest.param(_too_large(20_001), id="too-large"),
        pytest.param(
            VcsFile(
                "assets/blob.bin",
                "modified",
                _PNG_BLOB,
                None,
                4_000,
                0,
                4_000,
                None,
                omission_reason=OmissionReason.BINARY,
            ),
            id="binary",
        ),
        pytest.param(
            VcsFile("package-lock.json", "modified", None, None, 4_000, 0, 4_000, None),
            id="generated",
        ),
        pytest.param(
            VcsFile(
                "src/empty.py",
                "added",
                _TEXT_BLOB,
                None,
                0,
                0,
                0,
                "",
                size=0,
                git_mode="100644",
            ),
            id="empty-file",
        ),
        pytest.param(
            VcsFile("src\\bad.py", "modified", _TEXT_BLOB, None, 4_000, 0, 4_000, None),
            id="unsupported-path",
        ),
        pytest.param(
            VcsFile("src/moved.py", "renamed", _TEXT_BLOB, None, 4_000, 0, 4_000, None),
            id="renamed-missing-previous",
        ),
        pytest.param(
            VcsFile("src/moved.py", "renamed", _TEXT_BLOB, "src\\old.py", 4_000, 0, 4_000, None),
            id="renamed-unsupported-previous",
        ),
        pytest.param(
            VcsFile("src/copied.py", "copied", _TEXT_BLOB, None, 4_000, 0, 4_000, None),
            id="copied-missing-previous",
        ),
        pytest.param(
            VcsFile("src/copied.py", "copied", _TEXT_BLOB, "src\\src.py", 4_000, 0, 4_000, None),
            id="copied-unsupported-previous",
        ),
        pytest.param(
            VcsFile(
                "assets/nul.dat",
                "modified",
                _TEXT_BLOB,
                None,
                4_000,
                0,
                4_000,
                "@@ -1 +1 @@\n+\x00",
            ),
            id="nul-patch-binary",
        ),
    ],
)
def test_three_thousand_allowed_lines_beside_uncounted_file_calls_model(
    uncounted: VcsFile,
) -> None:
    outcome = _run((_text(3_000), uncounted), files_changed=2, version="v5")
    build = _context(outcome.trace)

    assert outcome.skipped is None
    assert outcome.result is True
    assert build["status"] == "review"
    assert build["reason"] is None
    assert build["coverage"]["reviewed_files"] == 1
    assert any(call.get("operation") == "review" for call in _calls(outcome.trace))


def test_three_thousand_one_allowed_lines_next_to_too_large_stops_as_diff_too_large() -> None:
    outcome = _run((_text(3_001), _too_large(20_001)), files_changed=2, version="v5")
    build = _context(outcome.trace)

    assert outcome.skipped is None
    assert outcome.result is True
    assert build["status"] == "summary_only"
    assert build["reason"] == "diff_too_large"
    _assert_no_model_call(outcome.trace)


def test_legacy_technical_only_change_is_not_summary_only_no_reviewable_files() -> None:
    # v2 is legacy. One too-large line is the inventory #130 left on the model path.
    too_large = VcsFile(
        "data/large.txt",
        "modified",
        _TEXT_BLOB,
        None,
        1,
        0,
        1,
        None,
        omission_reason=OmissionReason.TOO_LARGE,
    )
    outcome = _run((too_large,), files_changed=1, version="v2")

    assert outcome.skipped is None
    assert outcome.result is True
    assert outcome.stored[0].omission_reason == "too_large"
    assert all(not row.summary_only for row in outcome.stored)
    assert any(call.get("operation") == "review" for call in _calls(outcome.trace))


def _builds(trace: Trace) -> list[dict[str, Any]]:
    builds = [response for tool, _, response in trace.steps if tool == "context.build"]
    assert builds
    assert all(isinstance(item, dict) for item in builds)
    return [item for item in builds if isinstance(item, dict)]


def test_a_second_attempt_of_residual_files_keeps_no_reviewable_files() -> None:
    # A legacy run (≤ v3, CVS §8.3); on the snapshot path the same set is no-text partial
    # (test_a_second_attempt_without_text_stays_partial_without_summary_only).
    missing = VcsFile("src/note.txt", "modified", _TEXT_BLOB, None, 3, 0, 3, None)
    outcome = _run((missing,), files_changed=1, attempts=2, version="v2")
    builds = _builds(outcome.trace)

    assert [item["reason"] for item in builds] == ["no_reviewable_files", "no_reviewable_files"]
    assert builds[0]["coverage"] == builds[1]["coverage"]
    assert builds[0]["coverage"]["reviewed_files"] == 0
    assert outcome.stored and all(row.summary_only for row in outcome.stored)
    assert len(outcome.published) == 2
    assert all(isinstance(item, NoModelAnswer) for item in outcome.published)
    _assert_no_model_call(outcome.trace)
    _assert_named_summary("no_reviewable_files")


def test_a_second_attempt_of_an_incomplete_list_keeps_its_reason() -> None:
    outcome = _run((_text(1),), files_changed=2, attempts=2)
    builds = _builds(outcome.trace)

    assert [item["reason"] for item in builds] == [
        "diff_inventory_incomplete",
        "diff_inventory_incomplete",
    ]
    assert builds[0]["coverage"] == builds[1]["coverage"]
    assert builds[0]["coverage"]["reviewed_files"] == 0
    assert outcome.stored and all(row.summary_only for row in outcome.stored)
    assert len(outcome.published) == 2
    _assert_no_model_call(outcome.trace)
    _assert_named_summary("diff_inventory_incomplete")


def test_a_second_attempt_over_the_line_limit_stays_diff_too_large() -> None:
    outcome = _run((_text(3_001),), files_changed=1, attempts=2)
    builds = _builds(outcome.trace)

    assert [item["reason"] for item in builds] == ["diff_too_large", "diff_too_large"]
    assert builds[0]["coverage"] == builds[1]["coverage"]
    assert builds[0]["coverage"]["reviewed_files"] == 0
    assert builds[0]["coverage"]["status"] == "partial"
    _assert_no_model_call(outcome.trace)
    _assert_named_summary("diff_too_large")


def test_residual_unreviewable_file_makes_no_model_call() -> None:
    # Complete inventory, not a proven exclusion, not a legacy technical skip: the patch
    # is missing and the blob is ordinary text, so the builder's reason is no_reviewable_files.
    # A legacy run (≤ v3, CVS §8.3); on the snapshot path the same set is no-text partial
    # (test_a_snapshot_run_without_text_is_partial_without_summary_only_or_a_model_call).
    missing = VcsFile("src/note.txt", "modified", _TEXT_BLOB, None, 3, 0, 3, None)
    outcome = _run((missing,), files_changed=1, version="v2")
    build = _context(outcome.trace)

    assert outcome.skipped is None
    assert outcome.result is True
    assert build["diff"]["file_list_complete"] is True
    assert outcome.stored[0].omission_reason == "missing_patch"
    assert build["coverage"]["status"] == "partial"
    assert "missing_patch" in build["coverage"]["reason_counts"]
    assert build["status"] == "summary_only"
    assert build["reason"] == "no_reviewable_files"
    assert outcome.stored and all(
        row.summary_only and row.review_patch is None for row in outcome.stored
    )
    _assert_summary_only_trace(outcome.trace)
    _assert_no_model_call(outcome.trace)
    _assert_published_without_a_model(outcome.published)
    _assert_named_summary("no_reviewable_files")


_LOCK = VcsFile("package-lock.json", "modified", None, None, 4, 0, 4, "@@ -1 +1 @@\n-a\n+b")
_TOO_LARGE = VcsFile(
    "data/large.txt",
    "modified",
    _TEXT_BLOB,
    None,
    1,
    0,
    1,
    None,
    omission_reason=OmissionReason.TOO_LARGE,
)


@pytest.mark.parametrize(
    ("files", "reasons", "exclusions"),
    [
        ((_missing(3),), {"missing_patch": 1}, {}),
        ((_missing(0),), {"missing_patch": 1}, {}),
        ((_missing(3_000),), {"missing_patch": 1}, {}),
        # A hunk shorter than its header: GitHub sends it, the parser cannot read it.
        ((_missing(3, "@@ -1,2 +1,2 @@\n-a\n+b"),), {"patch_malformed": 1}, {}),
        # The parser keeps a truncated patch only with a hunk; this one has no line.
        ((_missing(3, "@@ -0,0 +0,0 @@"),), {"patch_truncated": 1}, {}),
        ((_missing(3), _LOCK), {"missing_patch": 1}, {"generated": 1}),
        ((_missing(3), _TOO_LARGE), {"missing_patch": 1, "too_large": 1}, {}),
        (
            (_missing(3), _LOCK, _TOO_LARGE),
            {"missing_patch": 1, "too_large": 1},
            {"generated": 1},
        ),
    ],
    ids=[
        "missing",
        "zero-counters",
        "three-thousand-lines",
        "malformed",
        "empty-hunk",
        "with-exclusion",
        "with-technical-skip",
        "with-both",
    ],
)
def test_a_snapshot_run_without_text_is_partial_without_summary_only_or_a_model_call(
    files: tuple[VcsFile, ...], reasons: dict[str, int], exclusions: dict[str, int]
) -> None:
    # CVS §2.2: complete inventory, at most 3 000 counted lines, incomplete files and
    # no analysable text. A v5 run is published with the backend result, not summary-only.
    outcome = _run(files, files_changed=len(files), version="v5")
    build = _context(outcome.trace)

    assert outcome.skipped is None
    assert outcome.result is True
    assert build["diff"]["file_list_complete"] is True
    assert build["status"] == "no_reviewable_text"
    assert build["reason"] == "no_reviewable_text"
    assert build["blocks"] == []
    assert build["coverage"]["status"] == "partial"
    assert build["coverage"]["reviewed_files"] == 0
    assert build["coverage"]["reason_counts"] == reasons
    assert build["coverage"]["exclusion_counts"] == exclusions
    assert outcome.stored and not any(row.summary_only for row in outcome.stored)
    assert all(row.review_patch is None for row in outcome.stored)
    assert [tool for tool, _, _ in outcome.trace.steps] == [
        "policy.load",
        "vcs.fetch_diff",
        "context.build",
    ]
    _assert_no_model_call(outcome.trace)
    _assert_published_without_a_model(outcome.published)


def test_a_truncated_patch_with_rows_runs_review_with_l1_and_partial_coverage() -> None:
    # CVS §2.2: a truncated patch with surviving rows contributes L1 hunks and partial coverage.
    outcome = _run((_missing(3, "@@ -0,0 +1 @@\n+x\n"),), files_changed=1, version="v5")
    build = _context(outcome.trace)

    assert outcome.skipped is None
    assert outcome.result is True
    assert build["status"] == "review"
    assert build["reason"] is None
    assert [
        (block["level"], block["path"]) for block in build["blocks"] if block["level"] == "L1"
    ] == [("L1", "src/note.txt")]
    assert build["coverage"]["status"] == "partial"
    assert build["coverage"]["reason_counts"] == {"patch_truncated": 1}
    assert any(call.get("operation") == "review" for call in _calls(outcome.trace))


def test_truncated_patch_alongside_code_contributes_l1_hunks_and_body_only_findings() -> None:
    truncated = _missing(3, "@@ -0,0 +1 @@\n+x\n")
    outcome = _run((_text(1), truncated), files_changed=2, version="v5")
    build = _context(outcome.trace)

    assert build["status"] == "review"
    assert sorted(block["path"] for block in build["blocks"] if block["level"] == "L1") == [
        "src/app.py",
        "src/note.txt",
    ]
    assert build["coverage"]["status"] == "partial"
    assert build["coverage"]["reviewed_files"] == 1
    assert build["coverage"]["reason_counts"] == {"patch_truncated": 1}

    assert outcome.stored is not None
    changed, omitted = review_files_from_snapshots(outcome.stored)
    assert [item.path for item in changed] == ["src/app.py", "src/note.txt"]
    assert omitted == ()

    pr = VcsPullRequest(
        PullRequestLocator(17, "octo/repo", 7),
        _HEAD,
        _BASE,
        PullRequestMeta("t", None, "octo", "f", "main", (), 2, 4, 0, False, False),
    )
    context = ReviewContext(
        system="system",
        rules=(),
        agents_md=None,
        conventions=RepoConventions(_PATTERNS, _RECOMMENDATIONS),
        pr_meta=replace(pr.meta, head_sha=_HEAD, diff_old_sha="c" * 40),
        changed_files=changed,
        omitted_files=omitted,
    )
    manifest = PromptBuilder().build_manifest(context, call_id=_RUN, stage="review")
    verify_provenance_pre_send_guard(manifest, context=context)

    v2 = ReviewFindingV2(
        path="src/note.txt",
        start_line=None,
        line=1,
        severity="high",
        category="correctness",
        title="Truncated line issue",
        body="Detail",
        confidence=0.95,
        suggestion=None,
        rule_name=None,
        evidence_refs=[
            EvidenceRef(block_id=file_block_id("src/note.txt"), start_line=1, end_line=1)
        ],
    )
    empty_hunk_snapshot = DiffSnapshot(
        "src/empty_hunk.py",
        "@@ -0,0 +0,0 @@",
        _TEXT_BLOB,
        additions=2,
        changes=2,
        review_patch="@@ -0,0 +0,0 @@",
    )
    filtered_changed, filtered_omitted = review_files_from_snapshots([empty_hunk_snapshot])
    assert filtered_changed == ()
    assert filtered_omitted == ("src/empty_hunk.py",)
    assert validate_v2_coordinates(v2, changed, original_files=changed) == (True, None)
    assert validate_v2_attribution(v2, manifest, pr_meta=context.pr_meta) == (True, None)

    diff_map = build_diff_map(
        pr,
        (_text(1), truncated),
        provider=VcsProviderName.GITHUB,
        repository_id=_REPOSITORY,
        diff_old_sha="c" * 40,
    )
    assert (
        resolve_anchor(diff_map, path="src/note.txt", start_line=None, line=1)
        is AnchorRejection.INCOMPLETE_DIFF
    )

    candidate = {
        "path": "src/note.txt",
        "start_line": None,
        "line": 1,
        "severity": "high",
        "category": "correctness",
        "title": "Truncated line issue",
        "body": "Detail",
        "confidence": 0.95,
        "suggestion": None,
        "rule_name": None,
        "evidence_refs": [
            {"block_id": file_block_id("src/note.txt"), "start_line": 1, "end_line": 1}
        ],
    }

    # Positive path: truncated-file finding passes ReflectionPass verifier with hunk evidence,
    # and post-processing demotes it to body_only because the file anchor is INCOMPLETE_DIFF.
    verified = _run(
        (_text(1), truncated),
        files_changed=2,
        version="v5",
        model_findings=(candidate,),
        verifier_lines=(1, 1),
    )
    assert any(call.get("operation") == "verify" for call in _calls(verified.trace))
    published = verified.published[0]
    assert isinstance(published, Mapping)
    raw_findings = published["findings"]
    raw_summary = published["summary"]
    assert isinstance(raw_findings, list)
    assert isinstance(raw_summary, Mapping)
    verified_findings = [
        ReviewFinding(
            path=item["path"],
            start_line=item["start_line"],
            line=item["line"],
            severity=item["severity"],
            category=item["category"],
            title=item["title"],
            body=item["body"],
            confidence=item["confidence"],
            suggestion=item["suggestion"],
            rule_name=item["rule_name"],
        )
        for item in raw_findings
    ]
    assert [item.path for item in verified_findings] == ["src/note.txt"]
    processed = FindingsPostProcessor.from_default_patterns().process(
        ReviewOutput(
            summary=ReviewSummary(
                problem=str(raw_summary["problem"]),
                done_well=str(raw_summary["done_well"]),
                effort=raw_summary["effort"],
            ),
            findings=verified_findings,
        ),
        diff_map=diff_map,
        checked_paths=frozenset(item.path for item in changed),
        rule_names=frozenset(),
    )
    assert processed.inline == ()
    assert [item.finding.path for item in processed.body_only] == ["src/note.txt"]

    # Negative path 1: verifier cites unshown lines on the truncated file -> fails verification.
    with pytest.raises(VerificationInvalidOutputError, match="is not shown in verifier manifest"):
        _run(
            (_text(1), truncated),
            files_changed=2,
            version="v5",
            model_findings=(candidate,),
            verifier_lines=(99, 99),
        )

    # Negative path 2: reviewer candidate itself cites unshown lines -> dropped before verifier.
    bad_candidate = {
        **candidate,
        "evidence_refs": [
            {"block_id": file_block_id("src/note.txt"), "start_line": 99, "end_line": 99}
        ],
    }
    rejected_reviewer = _run(
        (_text(1), truncated),
        files_changed=2,
        version="v5",
        model_findings=(bad_candidate,),
    )
    assert not any(call.get("operation") == "verify" for call in _calls(rejected_reviewer.trace))
    reviewer_published = rejected_reviewer.published[0]
    assert isinstance(reviewer_published, Mapping)
    assert reviewer_published["findings"] == []


def test_review_files_from_snapshots_moves_empty_hunk_patch_to_omitted() -> None:
    empty_hunk = DiffSnapshot(
        "src/empty_hunk.py",
        "@@ -0,0 +0,0 @@",
        _TEXT_BLOB,
        additions=2,
        changes=2,
        review_patch="@@ -0,0 +0,0 @@",
    )
    changed, omitted = review_files_from_snapshots([empty_hunk])
    assert changed == ()
    assert omitted == ("src/empty_hunk.py",)


def test_a_second_attempt_without_text_stays_partial_without_summary_only() -> None:
    outcome = _run((_missing(3),), files_changed=1, attempts=2, version="v5")
    builds = _builds(outcome.trace)

    assert [item["status"] for item in builds] == ["no_reviewable_text", "no_reviewable_text"]
    assert builds[0]["coverage"] == builds[1]["coverage"]
    assert builds[0]["coverage"]["status"] == "partial"
    assert outcome.stored and not any(row.summary_only for row in outcome.stored)
    assert len(outcome.published) == 2
    assert all(isinstance(item, NoModelAnswer) for item in outcome.published)
    _assert_no_model_call(outcome.trace)


@pytest.mark.parametrize("version", ["v2", "v5"])
def test_proven_exclusions_in_an_incomplete_list_are_summary_only(version: str) -> None:
    # files_changed is larger than the visible lock and binary, so the list is not a proof
    # that every change is excluded and the stop must not become skipped.
    files = (
        VcsFile(
            "package-lock.json",
            "modified",
            None,
            None,
            4,
            0,
            4,
            "@@ -1 +1 @@\n-a\n+b",
        ),
        VcsFile("assets/logo.png", "modified", _PNG_BLOB, None, 0, 0, 0, None),
    )
    outcome = _run(files, files_changed=3, blobs={_PNG_BLOB: _PNG}, version=version)
    build = _context(outcome.trace)

    assert outcome.skipped is None
    assert outcome.result is True
    assert build["status"] == "summary_only"
    assert build["reason"] == "diff_inventory_incomplete"
    assert build["coverage"]["status"] == "partial"
    assert build["coverage"]["reviewed_files"] == 0
    assert build["coverage"]["reason_counts"] == {"diff_inventory_incomplete": 1}
    assert build["coverage"]["exclusion_counts"] == {"generated": 1, "binary": 1}
    _assert_no_model_call(outcome.trace)
    _assert_published_without_a_model(outcome.published)


def test_a_masked_text_file_stays_excluded_for_each_summary_only_reason() -> None:
    masked = VcsFile("generated/notes.py", "added", _TEXT_BLOB, None, 1, 0, 1, _added_patch(1))
    lock = VcsFile(
        "package-lock.json",
        "modified",
        None,
        None,
        4,
        0,
        4,
        "@@ -1 +1 @@\n-a\n+b",
    )
    missing = VcsFile("src/note.txt", "modified", _TEXT_BLOB, None, 3, 0, 3, None)
    cases = (
        ((_text(3_001), masked, lock), 3, "diff_too_large", {"summary_only": 1}),
        (
            (_text(1), masked, lock),
            4,
            "diff_inventory_incomplete",
            {"diff_inventory_incomplete": 1, "summary_only": 1},
        ),
        ((missing, masked, lock), 3, "no_reviewable_files", {"missing_patch": 1}),
    )
    # A legacy run (≤ v3, CVS §8.3): on the snapshot path the last case is no-text partial
    # (tests/test_summary_only_masked_publication_postgres.py).
    for files, files_changed, reason, reasons in cases:
        outcome = _run(files, files_changed=files_changed, version="v2")
        build = _context(outcome.trace)
        assert build["reason"] == reason, reason
        assert build["coverage"]["status"] == "partial"
        assert build["coverage"]["reviewed_files"] == 0
        assert build["coverage"]["reason_counts"] == reasons
        assert build["coverage"]["exclusion_counts"] == {"ignored": 1, "generated": 1}
        assert outcome.stored is not None
        masked_row = next(row for row in outcome.stored if row.filename == "generated/notes.py")
        assert masked_row.summary_only is False
        assert masked_row.review_patch is None
        _assert_no_model_call(outcome.trace)
        _assert_published_without_a_model(outcome.published)


@pytest.mark.parametrize(
    ("rules", "collapsed_record", "expected_reasons"),
    [
        (
            b"```review-ignore\nvendor/**\n```\n",
            {
                "old_path": "vendor/lib.go",
                "new_path": "vendor/lib.go",
                "new_file": False,
                "deleted_file": False,
                "renamed_file": False,
                "diff": "",
                "collapsed": True,
            },
            None,
        ),
        (
            b"```review-ignore\nother/**\n```\n",
            {
                "old_path": "vendor/lib.go",
                "new_path": "vendor/lib.go",
                "new_file": False,
                "deleted_file": False,
                "renamed_file": False,
                "diff": "",
                "collapsed": True,
            },
            ["unknown_line_counts"],
        ),
        (
            b"```review-ignore\nvendor/**\n```\n",
            {
                "old_path": "vendor/a\x85b.go",
                "new_path": "vendor/lib.go",
                "new_file": False,
                "deleted_file": False,
                "renamed_file": True,
                "diff": "",
                "collapsed": True,
            },
            ["file_count_mismatch"],
        ),
    ],
    ids=["ignored", "unignored", "unsafe-rename-never-ignored"],
)
def test_gitlab_collapsed_file_with_review_ignore_decides_completeness_after_masks(
    rules: bytes,
    collapsed_record: dict[str, Any],
    expected_reasons: list[str] | None,
) -> None:
    import httpx

    from app.modules.integrations.gitlab.infrastructure.run_http import GitLabRunHttp
    from app.modules.reviews.application.vcs_diff import VcsProvider
    from app.modules.reviews.infrastructure.gitlab_vcs import HttpGitLabVcsProvider
    from tests.gitlab_run_fakes import INPUT, POLICY, Credentials, Router

    class _Selector:
        def __init__(self, provider: VcsProvider) -> None:
            self._provider = provider

        def select(self, locator: PullRequestLocator) -> VcsProvider | None:
            return self._provider

    class _GitLabRuns(Runs):
        async def get_run_vcs_input(self, run_id: UUID) -> RunVcsInput:
            return RunVcsInput(
                _CODE_CHANGE,
                INPUT.repository_id,
                INPUT.head_sha,
                INPUT.base_sha,
                INPUT.locator,
            )

    router = Router()
    router.canonical["changes_count"] = "2"
    router.files = [
        {
            **router.files[0],
            "old_path": "src/app.py",
            "new_path": "src/app.py",
            "renamed_file": False,
        },
        collapsed_record,
    ]
    trace = Trace()
    runs = _GitLabRuns(version="v5")
    store = _store("v5")
    publisher = Publisher()

    async def scenario() -> None:
        async with GitLabRunHttp(
            credentials=Credentials(),
            origin_policy=POLICY,
            transport=httpx.MockTransport(router.response),
        ) as http:
            vcs = HttpGitLabVcsProvider(http=http)
            stage = ReviewContextStage(
                checkpoint=_checkpoint,
                runs=runs,
                vcs=vcs,
                merge_base=vcs,
                prepare_policy=PreparePolicySnapshot(
                    uow_factory=lambda: Uow(store),
                    source_factory=lambda pins: Policy(rules=rules),
                ),
                context_builder=lambda run: BuildReviewContext(
                    source=Repository(), parser=Parser(), counter=LegacyTokenCounter()
                ),
                trace=trace,
                payloads=DiffFlag(runs),
            )
            processor = ReviewRunProcessor(
                runs,
                None,
                conventions=GenerateRepoConventions(
                    PolicyFilteredConventionsSource(ConventionsSource(), stage.excluded),
                    ConventionsModel(trace),
                    lambda: ConventionsUow(ConventionsStore(trace)),
                ),
                vcs_provider_selector=_Selector(vcs),
                trace=trace,
                uow_factory=processing_uow(runs),
                context_stage=stage,
            )
            pipeline = ExecuteReviewRun(
                processor,
                Prompts(runs),
                Model(trace, 2),
                publisher,
                context_filter=stage,
                reflection_pass=ReflectionPass(Verifier(trace)),
            )
            assert await pipeline.execute(_RUN) is True

    asyncio.run(scenario())
    build = _context(trace)
    if expected_reasons is None:
        assert build["diff"]["file_list_complete"] is True
        assert "incomplete_reasons" not in build["diff"]
        assert build["coverage"]["status"] == "complete"
        assert build["coverage"]["reviewed_files"] == 1
        assert build["coverage"]["exclusion_counts"] == {"ignored": 1}
        assert build["coverage"]["exclusions"] == [
            {"path": None, "reason": "ignored", "change_type": "modified"}
        ]
        assert any(call.get("operation") == "review" for call in _calls(trace))
    else:
        assert build["diff"]["file_list_complete"] is False
        assert build["diff"]["incomplete_reasons"] == expected_reasons
        assert build["status"] == "summary_only"
        assert build["reason"] == "diff_inventory_incomplete"
        _assert_no_model_call(trace)
        _assert_published_without_a_model(publisher.published)


def test_summary_only_line_falls_back_by_reason() -> None:
    assert summary_only_line(None) == _DIFF_TOO_LARGE
    unknown = summary_only_line("future_reason")
    assert unknown == "Построчное AI-ревью не выполнено"
    assert "превышен лимит diff" not in unknown
    assert summary_only_line("diff_too_large") == _DIFF_TOO_LARGE
    assert summary_only_line("diff_inventory_incomplete") == _DIFF_INVENTORY_INCOMPLETE
    assert summary_only_line("no_reviewable_files") == _NO_REVIEWABLE_FILES


def test_non_summary_only_stops_do_not_set_summary_only_stop_marker() -> None:
    empty = _run((), files_changed=0, version="v5")
    assert "summary_only_stop" not in _context(empty.trace)

    ignored = _run(
        (VcsFile("generated/lock.json", "modified", _TEXT_BLOB, None, 1, 0, 1, _added_patch(1)),),
        files_changed=1,
        version="v5",
    )
    assert "summary_only_stop" not in _context(ignored.trace)

    no_text = _run((_missing(3),), files_changed=1, version="v5")
    assert _context(no_text.trace)["status"] == "no_reviewable_text"
    assert "summary_only_stop" not in _context(no_text.trace)
