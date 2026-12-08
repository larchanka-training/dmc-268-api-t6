"""Final results describe the complete patches actually sent to the model."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest

from app.modules.reviews.application.check_runs import (
    CheckRunReport,
    CheckRunTarget,
    check_run_view,
)
from app.modules.reviews.application.execute_review import (
    ExecuteReviewRun,
    ReviewPromptInput,
    ReviewReply,
)
from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.policy_snapshot import PolicySnapshot
from app.modules.reviews.application.prompt_builder import (
    ChangedFile,
    DiffLine,
    PromptBuilder,
    PullRequestMeta,
    RepoConventions,
    ReviewContext,
    file_block_id,
)
from app.modules.reviews.application.reflection_pass import ReflectionPass
from app.modules.reviews.application.review_context import ReviewContextPayload
from app.modules.reviews.application.review_output import (
    DroppedCandidateRecord,
    ReviewFinding,
    VerifiedReviewOutput,
    incomplete_review_paths,
)
from app.modules.reviews.application.run_coverage import CoverageStatus
from app.modules.reviews.application.saved_review_result import read_saved_review_result
from app.modules.reviews.application.store_review_output import StoreReviewOutput
from app.modules.reviews.application.verdict import SeverityThresholdValue
from app.modules.reviews.infrastructure.llm.models import GatewayReviewModel
from tests.clean_without_text_fakes import (
    Queue,
    Repository,
    Uow,
    _CheckpointRepository,
    answer,
    finalize,
    finding,
)
from tests.execute_review_fakes import (
    FakeVerifierModel,
    _AcceptingCheckpointPublisher,
    _make_test_snapshot,
    conventions,
)
from tests.run_coverage_fakes import code_snapshot, coverage
from tests.test_gateway_review_model import RUN, Transport, _gateway
from tests.verifier_pipeline_fakes import NullSuggestionParser

_RUN = UUID(int=213)


@pytest.mark.parametrize("severity", [None, "info", "high", "medium"])
def test_unknown_path_drop_downgrades_before_summary_verdict_and_storage(
    severity: str | None,
) -> None:
    findings = [finding("@private/hidden.py")]
    if severity is not None:
        findings.append(finding("src/app.py", severity))
        findings.sort(key=lambda item: {"high": 0, "medium": 1, "info": 2}[str(item["severity"])])
    repository, queue = finalize(coverage([code_snapshot()]), findings)
    saved = repository.response
    assert saved["coverage"]["status"] == "partial"
    assert saved["coverage"]["reason_counts"] == {"unknown_path": 1}
    assert saved["coverage"]["reasons"] == [
        {"path": None, "reason": "unknown_path", "change_type": None}
    ]
    assert (
        saved["verdict"]
        == {None: None, "info": None, "high": "blocking", "medium": "attention"}[severity]
    )
    assert "не удалось сопоставить замечание с доступным diff" in saved["summary"]["problem"]
    assert "@private" not in repository.body
    assert "**Verdict:** clean" not in repository.body
    assert queue.pointers[0].review_event == (
        "REQUEST_CHANGES" if severity == "high" else "COMMENT"
    )


class _Withheld:
    """The context stage as pass 2 sees it: a ``generated/**`` mask, a file the fetch
    marked generated and a binary file.

    Every name of a changed file under the mask or marked generated is a proven
    ignored file; the binary file is withheld but is not one of them.
    """

    diff_old_sha: str | None = None
    head_sha: str | None = None
    snapshot_for_llm: PolicySnapshot | None = None
    payload: ReviewContextPayload | None = None
    ignored_file_paths = frozenset(
        {
            "generated/api.py",
            "generated/gone.py",
            "src/moved.py",
            "generated/moved.py",
            "src/schema.py",
            "generated/logo.png",
        }
    )
    binary_file_paths = frozenset({"assets/logo.png"})

    def excluded(self, path: str) -> bool:
        return path.startswith("generated/") or path in {
            "src/moved.py",
            "src/schema.py",
            "assets/logo.png",
        }


def _review_beside_withheld_files(anchor: str) -> Repository:
    """Run a snapshot-path review whose only candidate is anchored on ``anchor``."""
    repository = _CheckpointRepository(
        coverage(
            [
                code_snapshot(),
                replace(code_snapshot(), filename="generated/api.py"),
                DiffSnapshot("generated/gone.py", "@@ -1 +0,0 @@\n-old", status="removed"),
                replace(
                    code_snapshot(),
                    filename="src/moved.py",
                    status="renamed",
                    previous_filename="generated/moved.py",
                ),
                DiffSnapshot("src/schema.py", None, omission_reason="generated"),
                DiffSnapshot("generated/logo.png", None, omission_reason="binary"),
                DiffSnapshot("assets/logo.png", None, omission_reason="binary"),
            ],
            rules="```review-ignore\ngenerated/**\n```\n",
        )
    )
    assert repository.coverage is not None and repository.coverage.status.value == "complete"
    committed: list[str] = []
    store = StoreReviewOutput(
        lambda: Uow(repository, committed),
        Queue(committed),
        worker_id="worker",
        expected_attempt=1,
        run_url=lambda _: None,
        parser=NullSuggestionParser(),
    )

    class Processor:
        async def prepare(self, run_id: UUID) -> Any:
            return conventions()

    class Prompts:
        async def get_review_prompt_input(self, run_id: UUID, saved: Any) -> ReviewPromptInput:
            return ReviewPromptInput(
                "Review carefully.",
                (),
                None,
                RepoConventions((), ()),
                (
                    ChangedFile("src/app.py", "modified", (DiffLine(1, "added", "new"),)),
                    ChangedFile("generated/api.py", "modified", (DiffLine(1, "added", "new"),)),
                ),
                ("assets/logo.png",),
                policy_snapshot=_make_test_snapshot(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("PR", None, "u", "b", "m", (), 6, 3, 3, False, False)

        async def draft_review(self, *, context: ReviewContext) -> dict[str, object]:
            assert [file.path for file in context.changed_files] == ["src/app.py"]
            value = answer()
            item = finding(anchor)
            item["evidence_refs"] = [
                {"block_id": file_block_id("src/app.py"), "start_line": 1, "end_line": 1}
            ]
            value["findings"] = [item]
            return value

    verifier = FakeVerifierModel({"decisions": []})
    assert asyncio.run(
        ExecuteReviewRun(
            Processor(),
            Prompts(),
            Model(),
            store,
            context_filter=_Withheld(),
            reflection_pass=ReflectionPass(verifier),
        ).execute(_RUN)
    )
    assert verifier.call_count == 0
    return repository


@pytest.mark.parametrize(
    "anchor",
    [
        "generated/api.py",
        "generated/gone.py",
        "src/moved.py",
        "src/schema.py",
        "generated/logo.png",
    ],
    ids=["masked", "masked-deleted", "renamed-out-of-mask", "fetch-generated", "masked-binary"],
)
def test_anchor_on_an_ignored_changed_file_is_dropped_without_lowering_coverage(
    anchor: str,
) -> None:
    # CVS §6.2 pass 2: the file's text is withheld by design, so the anchor is
    # ignored_file, not unknown_path, and that drop alone does not make coverage partial.
    repository = _review_beside_withheld_files(anchor)

    saved = repository.response
    assert saved["dropped"] == [{"index": 0, "drop_reason": "ignored_file"}]
    assert saved["coverage"]["status"] == "complete"
    assert saved["coverage"]["reason_counts"] == {}
    assert (saved["inline"], saved["body_only"]) == (0, 0)
    assert anchor not in repository.body
    assert "Unchecked authorization" not in repository.body


def test_invented_path_under_the_mask_stays_unknown_path_and_partial() -> None:
    # A mask match does not prove that the path is a changed file.
    saved = _review_beside_withheld_files("generated/invented.py").response

    assert saved["dropped"] == [{"index": 0, "drop_reason": "unknown_path"}]
    assert saved["coverage"]["status"] == "partial"
    assert saved["coverage"]["reason_counts"] == {"unknown_path": 1}


def test_binary_anchor_is_not_an_ignored_file_and_keeps_coverage_partial() -> None:
    saved = _review_beside_withheld_files("assets/logo.png").response

    assert saved["dropped"] == [{"index": 0, "drop_reason": "line_absent"}]
    assert saved["coverage"]["status"] == "partial"
    assert saved["coverage"]["reason_counts"] == {"line_absent": 1}


def test_actual_budget_fit_flows_through_reflection_early_return_and_finalization() -> None:
    lines = tuple(DiffLine(i + 1, "added", f"line_{i} = {i}") for i in range(400))
    patch = "@@ -0,0 +1,400 @@\n" + "\n".join("+" + line.content for line in lines)
    snapshot = replace(
        code_snapshot(),
        patch=patch,
        review_patch=patch,
        status="added",
        additions=400,
        deletions=0,
        changes=400,
    )
    repository = _CheckpointRepository(coverage([snapshot]))
    committed: list[str] = []
    queue = Queue(committed)
    store = StoreReviewOutput(
        lambda: Uow(repository, committed),
        queue,
        worker_id="worker",
        expected_attempt=1,
        run_url=lambda _: None,
        parser=NullSuggestionParser(),
    )

    class Processor:
        async def prepare(self, run_id: UUID) -> Any:
            return conventions()

    class Prompts:
        async def get_review_prompt_input(self, run_id: UUID, saved: Any) -> ReviewPromptInput:
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(),
                agents_md=None,
                conventions=RepoConventions((), ()),
                changed_files=(ChangedFile("src/app.py", "added", lines),),
                omitted_files=(),
                policy_snapshot=_make_test_snapshot(max_input_tokens=12_000),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("PR", None, "u", "b", "m", (), 1, 400, 0, False, False)

    transport = Transport(json.dumps(answer()))
    model = GatewayReviewModel(_gateway(transport), RUN, Model())

    class Publisher(_AcceptingCheckpointPublisher):
        async def execute(
            self, run_id: UUID, raw_output: Mapping[str, object] | str | bytes
        ) -> bool:
            assert isinstance(raw_output, VerifiedReviewOutput)
            assert raw_output.incomplete_paths == ("src/app.py",)
            return await store.execute(run_id, raw_output)

    pipeline = ExecuteReviewRun(
        Processor(),
        Prompts(),
        model,
        Publisher(),
        reflection_pass=ReflectionPass(FakeVerifierModel({"decisions": []})),
    )
    assert asyncio.run(pipeline.execute(_RUN)) is True
    [request] = transport.requests
    shown = request.messages[1].content.count('type="added"')
    assert 0 < shown < 400
    assert "line_399" not in request.messages[1].content
    assert repository.response["coverage"]["status"] == "partial"
    assert repository.response["coverage"]["reviewed_files"] == 0
    assert repository.response["coverage"]["reason_counts"] == {"review_input_incomplete": 1}
    assert repository.response["verdict"] is None
    assert "Проанализировано файлов с текстовыми изменениями: 0" in repository.body
    assert "**Verdict:** clean" not in repository.body


@pytest.mark.parametrize("omit_allowed", [False, True])
def test_actual_fit_marks_whole_allowed_omission_but_not_auxiliary_omitted_names(
    omit_allowed: bool,
) -> None:
    captured: list[VerifiedReviewOutput] = []

    class Processor:
        async def prepare(self, run_id: UUID) -> Any:
            return conventions()

    class Prompts:
        async def get_review_prompt_input(self, run_id: UUID, saved: Any) -> ReviewPromptInput:
            files: tuple[ChangedFile, ...] = (
                ChangedFile("src/app.py", "added", (DiffLine(1, "added", "x = 1"),)),
            )
            if omit_allowed:
                files += (
                    ChangedFile("src/huge.py", "added", (DiffLine(1, "added", "x" * 50_000),)),
                )
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(),
                agents_md=None,
                conventions=RepoConventions((), ()),
                changed_files=files,
                omitted_files=("auxiliary/context.py",),
                policy_snapshot=_make_test_snapshot(max_input_tokens=12_000),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("PR", None, "u", "b", "m", (), 2, 2, 0, False, False)

    transport = Transport(json.dumps(answer()))
    model = GatewayReviewModel(_gateway(transport), RUN, Model())

    class Publisher(_AcceptingCheckpointPublisher):
        async def execute(self, run_id: UUID, raw_output: Any) -> bool:
            assert isinstance(raw_output, VerifiedReviewOutput)
            captured.append(raw_output)
            return True

    assert asyncio.run(
        ExecuteReviewRun(
            Processor(),
            Prompts(),
            model,
            Publisher(),
            reflection_pass=ReflectionPass(FakeVerifierModel({"decisions": []})),
        ).execute(_RUN)
    )
    [request] = transport.requests
    assert 'path="src/app.py"' in request.messages[1].content
    assert 'path="src/huge.py"' not in request.messages[1].content
    assert captured[0].incomplete_paths == (("src/huge.py",) if omit_allowed else ())


@pytest.mark.parametrize("supported", [False, True])
@pytest.mark.parametrize("reply_kind", ["mapping", "snapshot_reply"])
def test_model_boundary_loss_survives_both_reflection_returns_without_outer_fit_loss(
    supported: bool,
    reply_kind: str,
) -> None:
    repository = _CheckpointRepository(coverage([code_snapshot()]))
    committed: list[str] = []
    queue = Queue(committed)
    store = StoreReviewOutput(
        lambda: Uow(repository, committed),
        queue,
        worker_id="worker",
        expected_attempt=1,
        run_url=lambda _: None,
        parser=NullSuggestionParser(),
    )

    class Processor:
        async def prepare(self, run_id: UUID) -> Any:
            return conventions()

    class Prompts:
        async def get_review_prompt_input(self, run_id: UUID, saved: Any) -> ReviewPromptInput:
            return ReviewPromptInput(
                "Review carefully.",
                (),
                None,
                RepoConventions((), ()),
                (ChangedFile("src/app.py", "modified", (DiffLine(1, "added", "new"),)),),
                (),
                policy_snapshot=_make_test_snapshot(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("PR", None, "u", "b", "m", (), 1, 1, 1, False, False)

        async def draft_review(
            self, *, context: ReviewContext
        ) -> VerifiedReviewOutput | ReviewReply:
            assert context.changed_files[0].lines == (DiffLine(1, "added", "new"),)
            value = answer()
            if supported:
                item = finding("src/app.py", "info")
                item["evidence_refs"] = [
                    {"block_id": file_block_id("src/app.py"), "start_line": 1, "end_line": 1}
                ]
                value["findings"] = [item]
            carrier = VerifiedReviewOutput(value, incomplete_paths=("src/app.py",))
            if reply_kind == "snapshot_reply":
                return ReviewReply(
                    carrier,
                    context,
                    PromptBuilder().build_manifest(context, call_id=UUID(int=7)),
                )
            return carrier

    class Verifier:
        async def verify(
            self, *, system_prompt: str, user_prompt: str, **_: object
        ) -> dict[str, object]:
            ids = re.findall(r'candidate_id="([^"]+)"', user_prompt)
            return {
                "decisions": [
                    {
                        "candidate_id": cid,
                        "status": "supported",
                        "reason": "OK",
                        "evidence_refs": [
                            {
                                "block_id": file_block_id("src/app.py"),
                                "start_line": 1,
                                "end_line": 1,
                            }
                        ],
                        "requirement_refs": [],
                    }
                    for cid in ids
                ]
            }

    assert asyncio.run(
        ExecuteReviewRun(
            Processor(),
            Prompts(),
            Model(),
            store,
            reflection_pass=ReflectionPass(Verifier()),
        ).execute(_RUN)
    )
    assert repository.response["coverage"]["status"] == "partial"
    assert repository.response["coverage"]["reviewed_files"] == 0
    assert repository.response["coverage"]["reason_counts"] == {"review_input_incomplete": 1}
    assert repository.response["severity_counts"]["info"] == int(supported)
    assert repository.response["verdict"] is None
    assert "**Verdict:** clean" not in repository.body


@pytest.mark.parametrize("supported", [False, True])
def test_outer_context_loss_survives_both_reflection_returns_without_carrier_loss(
    supported: bool,
) -> None:
    repository = _CheckpointRepository(
        coverage([code_snapshot(), replace(code_snapshot(), filename="src/lost.py")])
    )
    committed: list[str] = []
    queue = Queue(committed)
    store = StoreReviewOutput(
        lambda: Uow(repository, committed),
        queue,
        worker_id="worker",
        expected_attempt=1,
        run_url=lambda _: None,
        parser=NullSuggestionParser(),
    )

    class Processor:
        async def prepare(self, run_id: UUID) -> Any:
            return conventions()

    class Prompts:
        async def get_review_prompt_input(self, run_id: UUID, saved: Any) -> ReviewPromptInput:
            return ReviewPromptInput(
                "Review carefully.",
                (),
                None,
                RepoConventions((), ()),
                (
                    ChangedFile("src/app.py", "modified", (DiffLine(1, "added", "new"),)),
                    ChangedFile("src/lost.py", "modified", (DiffLine(1, "added", "new"),)),
                ),
                (),
                policy_snapshot=_make_test_snapshot(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("PR", None, "u", "b", "m", (), 2, 2, 2, False, False)

        async def draft_review(self, *, context: ReviewContext) -> ReviewReply:
            assert context.changed_files[0].lines == (DiffLine(1, "added", "new"),)
            value = answer()
            if supported:
                item = finding("src/app.py", "high")
                item["evidence_refs"] = [
                    {"block_id": file_block_id("src/app.py"), "start_line": 1, "end_line": 1}
                ]
                value["findings"] = [item]
            fitted = replace(context, changed_files=context.changed_files[:1])
            carrier = VerifiedReviewOutput(value, incomplete_paths=())
            return ReviewReply(
                carrier,
                fitted,
                PromptBuilder().build_manifest(fitted, call_id=UUID(int=8)),
            )

    class Verifier:
        async def verify(
            self, *, system_prompt: str, user_prompt: str, **_: object
        ) -> dict[str, object]:
            ids = re.findall(r'candidate_id="([^"]+)"', user_prompt)
            return {
                "decisions": [
                    {
                        "candidate_id": cid,
                        "status": "supported",
                        "reason": "OK",
                        "evidence_refs": [
                            {
                                "block_id": file_block_id("src/app.py"),
                                "start_line": 1,
                                "end_line": 1,
                            }
                        ],
                        "requirement_refs": [],
                    }
                    for cid in ids
                ]
            }

    assert asyncio.run(
        ExecuteReviewRun(
            Processor(),
            Prompts(),
            Model(),
            store,
            reflection_pass=ReflectionPass(Verifier()),
        ).execute(_RUN)
    )
    assert repository.response["coverage"]["status"] == "partial"
    assert repository.response["coverage"]["reviewed_files"] == 1
    assert repository.response["coverage"]["reason_counts"] == {"review_input_incomplete": 1}
    assert repository.response["severity_counts"]["high"] == int(supported)
    assert repository.response["verdict"] == ("blocking" if supported else None)
    assert "**Verdict:** clean" not in repository.body


@pytest.mark.parametrize("loss", ["omitted", "prefix_cut", "original_truncated", "sent_truncated"])
def test_each_independent_patch_loss_withholds_reviewability(loss: str) -> None:
    lines = (DiffLine(1, "added", "one"), DiffLine(2, "added", "two"))
    original = ChangedFile("src/app.py", "added", lines)
    sent = original
    shown: tuple[ChangedFile, ...]
    if loss == "omitted":
        shown = ()
    elif loss == "prefix_cut":
        sent = replace(sent, lines=lines[:1])
        shown = (sent,)
    elif loss == "original_truncated":
        original = replace(original, total_lines=3)
        shown = (sent,)
    else:
        shown = (replace(sent, total_lines=3),)
    assert incomplete_review_paths((original,), shown) == ("src/app.py",)
    assert incomplete_review_paths((sent,), (sent,)) == ()


def _assert_partial_drop_check_run(saved: dict[str, Any]) -> None:
    assert saved["verdict"] is None
    assert "не удалось подтвердить замечание в доступном контексте" in saved["summary"]["problem"]
    result = read_saved_review_result(saved, head_sha="a" * 40, severities=())
    assert result is not None and result.coverage.status is CoverageStatus.PARTIAL
    view = check_run_view(
        CheckRunReport(
            CheckRunTarget(17, "octo/repo", "a" * 40, _RUN),
            "succeeded",
            1,
            verdict=result.verdict,
            coverage_status=result.coverage.status.value,
            saved_summary=result.summary,
        )
    )
    assert view.title == "AI-ревью: проверка неполная"
    assert view.conclusion == "neutral"
    assert "не удалось подтвердить замечание в доступном контексте" in view.summary


@pytest.mark.parametrize(
    "reason",
    [
        "line_absent",
        "cross_hunk_range",
        "anchor_not_visible",
        "evidence_not_shown",
        "insufficient_context",
    ],
)
def test_technical_candidate_drop_downgrades_complete_coverage_without_leaking_path(
    reason: str,
) -> None:
    repository = _CheckpointRepository(coverage([code_snapshot()]))
    committed: list[str] = []
    queue = Queue(committed)
    store = StoreReviewOutput(
        lambda: Uow(repository, committed),
        queue,
        worker_id="worker",
        expected_attempt=1,
        run_url=lambda _: None,
        parser=NullSuggestionParser(),
    )

    hunk_lines = (DiffLine(1, "added", "first"), DiffLine(5, "added", "second"))

    class Processor:
        async def prepare(self, run_id: UUID) -> Any:
            return conventions()

    class Prompts:
        async def get_review_prompt_input(self, run_id: UUID, saved: Any) -> ReviewPromptInput:
            lines = (
                (DiffLine(1, "added", "first"), DiffLine(2, "added", "second"))
                if reason == "anchor_not_visible"
                else hunk_lines
            )
            return ReviewPromptInput(
                "Review carefully.",
                (),
                None,
                RepoConventions((), ()),
                (ChangedFile("src/app.py", "modified", lines),),
                (),
                policy_snapshot=_make_test_snapshot(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("PR", None, "u", "b", "m", (), 1, 2, 0, False, False)

        async def draft_review(self, *, context: ReviewContext) -> ReviewReply:
            item = finding("src/app.py", "high")
            item["evidence_refs"] = [
                {
                    "block_id": file_block_id("src/app.py"),
                    "start_line": 99 if reason == "evidence_not_shown" else 1,
                    "end_line": 99 if reason == "evidence_not_shown" else 1,
                }
            ]
            if reason == "line_absent":
                item["line"] = 99
            elif reason == "cross_hunk_range":
                item["start_line"] = 1
                item["line"] = 5
            elif reason == "anchor_not_visible":
                item["line"] = 2
            fitted = (
                replace(
                    context,
                    changed_files=(
                        ChangedFile(
                            "src/app.py",
                            "modified",
                            (DiffLine(1, "added", "first"),),
                            total_lines=2,
                        ),
                    ),
                )
                if reason == "anchor_not_visible"
                else context
            )
            carrier = VerifiedReviewOutput(answer() | {"findings": [item]}, incomplete_paths=())
            return ReviewReply(
                carrier,
                fitted,
                PromptBuilder().build_manifest(fitted, call_id=UUID(int=8)),
            )

    class Verifier:
        async def verify(
            self, *, system_prompt: str, user_prompt: str, **_: object
        ) -> dict[str, object]:
            ids = re.findall(r'candidate_id="([^"]+)"', user_prompt)
            return {
                "decisions": [
                    {
                        "candidate_id": cid,
                        "status": (
                            "insufficient_context"
                            if reason == "insufficient_context"
                            else "supported"
                        ),
                        "reason": "Missing context.",
                        "evidence_refs": [],
                        "requirement_refs": [],
                    }
                    for cid in ids
                ]
            }

    assert asyncio.run(
        ExecuteReviewRun(
            Processor(),
            Prompts(),
            Model(),
            store,
            reflection_pass=ReflectionPass(Verifier()),
        ).execute(_RUN)
    )
    saved = repository.response
    assert saved["dropped"] == [{"index": 0, "drop_reason": reason}]
    assert saved["coverage"]["status"] == "partial"
    if reason == "anchor_not_visible":
        # Trimming a diff line in ExecuteReviewRun also records review_input_incomplete.
        assert saved["coverage"]["reviewed_files"] == 0
        assert saved["coverage"]["reason_counts"] == {
            "anchor_not_visible": 1,
            "review_input_incomplete": 1,
        }
        assert saved["coverage"]["reasons"] == [
            {"path": None, "reason": "anchor_not_visible", "change_type": None},
            {"path": "src/app.py", "reason": "review_input_incomplete", "change_type": None},
        ]
    else:
        assert saved["coverage"]["reviewed_files"] == 1
        assert saved["coverage"]["reason_counts"] == {reason: 1}
        assert saved["coverage"]["reasons"] == [
            {"path": None, "reason": reason, "change_type": None}
        ]
        assert "src/app.py" not in str(saved["coverage"])
    assert "**Verdict:** clean" not in repository.body
    _assert_partial_drop_check_run(saved)


def test_anchor_not_visible_pre_dropped_on_complete_coverage_still_downgrades() -> None:
    repository = Repository(coverage([code_snapshot()]))
    committed: list[str] = []
    queue = Queue(committed)
    pre_dropped = (
        DroppedCandidateRecord(
            finding=ReviewFinding(
                path="private/hidden.py",
                line=2,
                start_line=None,
                severity="high",
                category="security",
                title="Hidden risk",
                body="Potential leak.",
                suggestion=None,
                confidence=0.9,
                rule_name=None,
            ),
            drop_reason="anchor_not_visible",
            position=0,
        ),
    )
    store = StoreReviewOutput(
        lambda: Uow(repository, committed),
        queue,
        worker_id="worker",
        expected_attempt=1,
        run_url=lambda _: None,
        parser=NullSuggestionParser(),
    )
    assert asyncio.run(
        store.execute(_RUN, answer() | {"findings": []}, dropped_findings=pre_dropped)
    )
    saved = repository.response
    assert saved["coverage"]["status"] == "partial"
    assert saved["coverage"]["reviewed_files"] == 1
    assert saved["coverage"]["reason_counts"] == {"anchor_not_visible": 1}
    assert saved["coverage"]["reasons"] == [
        {"path": None, "reason": "anchor_not_visible", "change_type": None}
    ]
    assert "private/hidden.py" not in str(saved["coverage"])
    _assert_partial_drop_check_run(saved)


@pytest.mark.parametrize("benign_reason", ["lint_pattern", "duplicate", "severity_threshold"])
def test_benign_candidate_drops_keep_complete_coverage(benign_reason: str) -> None:
    threshold: SeverityThresholdValue = (
        "critical" if benign_reason == "severity_threshold" else "all"
    )
    repository = _CheckpointRepository(
        coverage([code_snapshot()]),
        severity_threshold=threshold,
    )
    committed: list[str] = []
    queue = Queue(committed)
    store = StoreReviewOutput(
        lambda: Uow(repository, committed),
        queue,
        worker_id="worker",
        expected_attempt=1,
        run_url=lambda _: None,
        parser=NullSuggestionParser(),
    )

    class Processor:
        async def prepare(self, run_id: UUID) -> Any:
            return conventions()

    class Prompts:
        async def get_review_prompt_input(self, run_id: UUID, saved: Any) -> ReviewPromptInput:
            return ReviewPromptInput(
                "Review carefully.",
                (),
                None,
                RepoConventions((), ()),
                (ChangedFile("src/app.py", "modified", (DiffLine(1, "added", "new"),)),),
                (),
                policy_snapshot=_make_test_snapshot(),
                severity_threshold=threshold,
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("PR", None, "u", "b", "m", (), 1, 1, 0, False, False)

        async def draft_review(self, *, context: ReviewContext) -> ReviewReply:
            ref = [{"block_id": file_block_id("src/app.py"), "start_line": 1, "end_line": 1}]
            if benign_reason == "lint_pattern":
                first = finding("src/app.py", "medium")
                first["title"] = "Unused import of os"
                first["body"] = "The unused import should be removed."
                first["evidence_refs"] = ref
                draft_findings = [first]
            elif benign_reason == "duplicate":
                first = finding("src/app.py", "medium")
                first["title"] = "Missing null check"
                first["evidence_refs"] = ref
                second = finding("src/app.py", "info")
                second["title"] = "missing null-check"
                second["confidence"] = 0.7
                second["evidence_refs"] = ref
                draft_findings = [first, second]
            else:
                first = finding("src/app.py", "medium")
                first["title"] = "Missing null check"
                first["evidence_refs"] = ref
                draft_findings = [first]
            carrier = VerifiedReviewOutput(
                answer() | {"findings": draft_findings}, incomplete_paths=()
            )
            return ReviewReply(
                carrier,
                context,
                PromptBuilder().build_manifest(context, call_id=UUID(int=8)),
            )

    class Verifier:
        async def verify(
            self, *, system_prompt: str, user_prompt: str, **_: object
        ) -> dict[str, object]:
            ids = re.findall(r'candidate_id="([^"]+)"', user_prompt)
            return {
                "decisions": [
                    {
                        "candidate_id": cid,
                        "status": "supported",
                        "reason": "Verified.",
                        "evidence_refs": [
                            {
                                "block_id": file_block_id("src/app.py"),
                                "start_line": 1,
                                "end_line": 1,
                            }
                        ],
                        "requirement_refs": [],
                    }
                    for cid in ids
                ]
            }

    assert asyncio.run(
        ExecuteReviewRun(
            Processor(),
            Prompts(),
            Model(),
            store,
            reflection_pass=ReflectionPass(Verifier()),
        ).execute(_RUN)
    )
    saved = repository.response
    assert saved["coverage"]["status"] == "complete"
    assert saved["coverage"]["reason_counts"] == {}
    assert saved["coverage"]["reasons"] == []
    expected_verdict = "attention" if benign_reason == "duplicate" else "clean"
    assert saved["verdict"] == expected_verdict
    expected_index = 1 if benign_reason == "duplicate" else 0
    assert saved["dropped"] == [{"index": expected_index, "drop_reason": benign_reason}]


def test_builtin_generated_dist_bundle_through_real_stage_drops_as_ignored_file() -> None:
    from datetime import datetime

    from app.modules.reviews.application.ast_resolution import RevisionTree
    from app.modules.reviews.application.ast_symbols import (
        AstFacts,
        AstFailureReason,
        ParseRequest,
    )
    from app.modules.reviews.application.policy_snapshot import (
        ExecutionProfile,
        PromptBindings,
    )
    from app.modules.reviews.application.prepare_policy_snapshot import PreparePolicySnapshot
    from app.modules.reviews.application.prompt_budget import EstimatedTokenCounter
    from app.modules.reviews.application.review_context import BuildReviewContext
    from app.modules.reviews.application.review_context_stage import ReviewContextStage
    from app.modules.reviews.application.review_ignore import parse_review_ignore
    from app.modules.reviews.application.run_coverage import (
        CoverageStatus,
        RunCoverage,
    )
    from app.modules.reviews.application.vcs_diff import (
        PullRequestLocator,
        VcsFile,
        VcsPullRequest,
        is_generated_path,
    )
    from tests.policy_snapshot_fakes import make_policy_document_missing

    snapshots = [
        code_snapshot(),
        DiffSnapshot(
            "dist/bundle.ts",
            "@@ -1 +1 @@\n-old\n+new",
            "b" * 40,
            "modified",
            None,
            1,
            1,
            2,
            omission_reason="generated",
        ),
    ]
    ignore = parse_review_ignore("")
    snap = PolicySnapshot(
        schema_version=1,
        snapshot_id=UUID(int=9001),
        run_id=_RUN,
        repository_id=UUID(int=9002),
        policy_base_sha="b" * 40,
        rules=make_policy_document_missing(".review/rules.md"),
        agents=make_policy_document_missing("AGENTS.md"),
        ignore_patterns=ignore.patterns,
        ignore_digest=ignore.digest,
        parser_profile="rules-markdown/v1",
        parser_version="4.0.0",
        matcher_version="review-ignore/v1",
        limits_version="policy-limits/v1",
        builtin_exclusions_version="builtin-exclusions/v1",
        priority_matcher_version="priority-matcher/v1",
        service_defaults_rule_version_id=UUID(int=9003),
        defaults_checksum="282d61c2da897152046db742fbd9bfda061ba1c71ce32759d47e042c06b0ff52",
        prompt_bindings=PromptBindings("c1", "c2", "c3"),
        execution_profile=ExecutionProfile.fast("m1", "m2"),
        policy_digest="d" * 64,
    )

    class _StageRuns:
        async def get_run_vcs_input(self, run_id: UUID) -> Any:
            from app.modules.reviews.application.process_run import RunVcsInput

            return RunVcsInput(
                UUID(int=9004),
                snap.repository_id,
                "a" * 40,
                snap.policy_base_sha,
                PullRequestLocator(17, "octo/repo", 7),
            )

        async def get_run_snapshots(self, run_id: UUID) -> list[DiffSnapshot]:
            return snapshots

        async def get_policy_snapshot(self, run_id: UUID) -> PolicySnapshot | None:
            return snap

    class _StageVcs:
        async def get_pull_request(self, locator: Any, *, checkpoint: Any) -> VcsPullRequest:
            return VcsPullRequest(
                locator,
                "a" * 40,
                "b" * 40,
                PullRequestMeta("PR", None, "u", "f", "main", (), 2, 2, 2, False, False),
            )

        async def get_diff(self, pr: VcsPullRequest, *, checkpoint: Any) -> tuple[VcsFile, ...]:
            return (
                VcsFile(
                    "src/app.py", "modified", "d" * 40, None, 1, 1, 2, "@@ -1 +1 @@\n-old\n+new"
                ),
                VcsFile("dist/bundle.ts", "modified", "b" * 40, None, 1, 1, 2, None),
            )

        async def get_merge_base(self, pr: VcsPullRequest, *, checkpoint: Any) -> str:
            return "c" * 40

        async def get_blob(self, locator: Any, blob_sha: str, *, checkpoint: Any) -> bytes:
            return b"new\n"

    class _StageSource:
        async def tree(self, revision: str) -> RevisionTree:
            return RevisionTree(revision, {}, complete=True)

        async def read_blob(self, blob_sha: str) -> bytes:
            return b"new\n"

    class _StageParser:
        async def parse_many(
            self, requests: tuple[ParseRequest, ...]
        ) -> dict[str, AstFacts | AstFailureReason]:
            return {
                req.key: AstFacts(req.language, "v1", (), (), (), None, False, False, (), ())
                for req in requests
            }

        async def aclose(self) -> None:
            return None

    class _NoopPolicyStore:
        async def get_snapshot(self, run_id: UUID) -> PolicySnapshot | None:
            return snap

        async def ensure_snapshot(self, *args: object, **kwargs: object) -> PolicySnapshot:
            return snap

    class _NoopPolicyUow:
        policy = _NoopPolicyStore()
        snapshots = policy

        async def __aenter__(self) -> _NoopPolicyUow:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def commit(self) -> None:
            return None

        async def rollback(self) -> None:
            return None

    class _NoopPolicySource:
        async def read_rules_and_agents(self, *args: object) -> tuple[Any, Any]:
            raise AssertionError("snapshot already present")

    class _RecordingTrace:
        def __init__(self) -> None:
            self.steps: list[tuple[str, Any]] = []

        async def record(
            self,
            run_id: UUID,
            tool: str,
            request: dict[str, Any],
            response: Any,
            started_at: datetime,
            duration_ms: int,
        ) -> None:
            self.steps.append((tool, response))

    async def _checkpoint() -> None:
        return None

    trace = _RecordingTrace()
    stage = ReviewContextStage(
        runs=_StageRuns(),
        checkpoint=_checkpoint,
        vcs=_StageVcs(),
        merge_base=_StageVcs(),
        prepare_policy=PreparePolicySnapshot(
            uow_factory=lambda: _NoopPolicyUow(),  # type: ignore[arg-type]
            source_factory=lambda _pins: _NoopPolicySource(),  # type: ignore[arg-type,return-value]
        ),
        context_builder=lambda _run_id: BuildReviewContext(
            source=_StageSource(), parser=_StageParser(), counter=EstimatedTokenCounter()
        ),
        trace=trace,
        builtin_excluded=is_generated_path,
    )
    payload = asyncio.run(stage.run(_RUN))
    assert payload is not None
    assert "dist/bundle.ts" in stage.ignored_file_paths

    cov_raw = trace.steps[-1][1]["coverage"]
    cov = RunCoverage(
        status=CoverageStatus(cov_raw["status"]),
        reviewed_files=cov_raw["reviewed_files"],
        stored_exclusion_counts=tuple(sorted(cov_raw["exclusion_counts"].items())),
        diff_digest=cov_raw["diff_digest"],
    )
    repository = _CheckpointRepository(cov)
    committed: list[str] = []
    store = StoreReviewOutput(
        lambda: Uow(repository, committed),
        Queue(committed),
        worker_id="worker",
        expected_attempt=1,
        run_url=lambda _: None,
        parser=NullSuggestionParser(),
    )

    class Processor:
        async def prepare(self, run_id: UUID) -> Any:
            return conventions()

    class Prompts:
        async def get_review_prompt_input(self, run_id: UUID, saved: Any) -> ReviewPromptInput:
            return ReviewPromptInput(
                "Review.",
                (),
                None,
                RepoConventions((), ()),
                (ChangedFile("src/app.py", "modified", (DiffLine(1, "added", "new"),)),),
                ("dist/bundle.ts",),
                policy_snapshot=_make_test_snapshot(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("PR", None, "u", "f", "main", (), 2, 2, 2, False, False)

        async def draft_review(self, *, context: ReviewContext) -> dict[str, object]:
            value = answer()
            item = finding("dist/bundle.ts")
            item["evidence_refs"] = [
                {"block_id": file_block_id("src/app.py"), "start_line": 1, "end_line": 1}
            ]
            value["findings"] = [item]
            return value

    verifier = FakeVerifierModel({"decisions": []})
    assert asyncio.run(
        ExecuteReviewRun(
            Processor(),
            Prompts(),
            Model(),
            store,
            context_filter=stage,
            reflection_pass=ReflectionPass(verifier),
        ).execute(_RUN)
    )
    assert verifier.call_count == 0
    saved = repository.response
    assert saved["dropped"] == [{"index": 0, "drop_reason": "ignored_file"}]
    assert saved["coverage"]["status"] == "complete"
    assert saved["coverage"]["exclusion_counts"] == {"generated": 1}
    assert "dist/bundle.ts" not in repository.body


def test_checkpoint_filter_input_hash_invalidates_on_binary_paths_change_and_keeps_empty_hash(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Binary paths enter _filter_input_sha256 only when non-empty (so deploy keeps empty hashes)
    and force reviewer rerun when binary_file_paths changes between checkpoint and restore."""
    from app.modules.reviews.application.execute_review import (
        _filter_input_sha256,
        _fitted_context_checkpoint,
    )
    from app.modules.reviews.application.store_review_output import AcceptedReviewCheckpoint

    changed_files = (ChangedFile("src/app.py", "modified", (DiffLine(1, "added", "new"),)),)
    assert _filter_input_sha256(changed_files, frozenset()) == _filter_input_sha256(
        changed_files, frozenset(), frozenset()
    )

    meta = PullRequestMeta("PR", None, "u", "f", "main", (), 1, 1, 1, False, False)
    saved_ctx = ReviewContext(
        system="Review.",
        rules=(),
        agents_md=None,
        conventions=RepoConventions((), ()),
        pr_meta=meta,
        changed_files=changed_files,
        omitted_files=(),
        policy_snapshot=_make_test_snapshot(),
    )
    checkpoint_meta = _fitted_context_checkpoint(
        saved_ctx,
        changed_files,
        frozenset(),
        frozenset({"a.png"}),
    )
    checkpoint = AcceptedReviewCheckpoint(
        output={"findings": [], "summary": answer()["summary"]},
        accepted_call_id=None,
        manifest=None,
        incomplete_paths=(),
        source_attempt=1,
        fitted_context=checkpoint_meta,
    )

    class _Filter:
        def __init__(self, binary_paths: frozenset[str]) -> None:
            self._binary_paths = binary_paths

        @property
        def diff_old_sha(self) -> str | None:
            return None

        @property
        def head_sha(self) -> str | None:
            return None

        @property
        def snapshot_for_llm(self) -> PolicySnapshot | None:
            return None

        @property
        def payload(self) -> None:
            return None

        @property
        def ignored_file_paths(self) -> frozenset[str]:
            return frozenset()

        @property
        def binary_file_paths(self) -> frozenset[str]:
            return self._binary_paths

        def excluded(self, path: str) -> bool:
            return path in self._binary_paths

    class _Processor:
        async def prepare(self, run_id: UUID) -> Any:
            return conventions()

    class _Prompts:
        async def get_review_prompt_input(self, run_id: UUID, saved: Any) -> ReviewPromptInput:
            return ReviewPromptInput(
                "Review.",
                (),
                None,
                RepoConventions((), ()),
                changed_files,
                (),
                policy_snapshot=_make_test_snapshot(),
            )

    class _Model:
        def __init__(self) -> None:
            self.draft_calls = 0

        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return meta

        async def draft_review(self, *, context: ReviewContext) -> dict[str, object]:
            self.draft_calls += 1
            return answer()

    class _ResumePublisher(_AcceptingCheckpointPublisher):
        def __init__(self, saved_cp: AcceptedReviewCheckpoint) -> None:
            super().__init__()
            self._saved = saved_cp

        async def load_accepted_output(self, run_id: UUID) -> AcceptedReviewCheckpoint | None:
            return self._saved

        async def execute(
            self, run_id: UUID, raw_output: Mapping[str, object] | str | bytes
        ) -> bool:
            return True

    # Matching binary_file_paths={"a.png"} reuses checkpoint without calling draft_review.
    model_reuse = _Model()
    assert asyncio.run(
        ExecuteReviewRun(
            _Processor(),
            _Prompts(),
            model_reuse,
            _ResumePublisher(checkpoint),
            context_filter=_Filter(frozenset({"a.png"})),
            reflection_pass=ReflectionPass(FakeVerifierModel({"decisions": []})),
        ).execute(_RUN)
    )
    assert model_reuse.draft_calls == 0

    # Changing binary_file_paths to empty set invalidates checkpoint and reruns reviewer.
    model_rerun = _Model()
    with caplog.at_level("INFO"):
        assert asyncio.run(
            ExecuteReviewRun(
                _Processor(),
                _Prompts(),
                model_rerun,
                _ResumePublisher(checkpoint),
                context_filter=_Filter(frozenset()),
                reflection_pass=ReflectionPass(FakeVerifierModel({"decisions": []})),
            ).execute(_RUN)
        )
    assert "Accepted review checkpoint cannot be reused" in caplog.text
    assert model_rerun.draft_calls == 1
