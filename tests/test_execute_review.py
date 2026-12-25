"""Behavioural contract for the ordinary review-worker completion pipeline."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest

from app.modules.reviews.application.check_runs import failure_reason
from app.modules.reviews.application.conventions import GeneratedConventions
from app.modules.reviews.application.execute_review import (
    ExecuteReviewRun,
    ReviewPromptInput,
    ReviewReply,
)
from app.modules.reviews.application.policy_errors import (
    PolicyError,
    PolicyErrorCode,
)
from app.modules.reviews.application.policy_snapshot import (
    PolicySnapshot,
)
from app.modules.reviews.application.prompt_builder import (
    ChangedFile,
    DiffLine,
    PromptBuilder,
    PullRequestMeta,
    RepoConventions,
    ReviewContext,
    ReviewRule,
)
from app.modules.reviews.application.reflection_pass import (
    ReflectionPass,
    VerificationInvalidOutputError,
    VerificationUnavailableError,
)
from app.modules.reviews.application.review_context import ReviewContextPayload
from app.modules.reviews.application.review_output import (
    InvalidReviewOutput,
    VerifiedReviewOutput,
)
from app.modules.reviews.application.run_failures import RunFailure, classify_failure
from tests.execute_review_fakes import (
    MAIN_BLOCK_ID,
    RUN_ID,
    FakeVerifierModel,
    _AcceptingCheckpointPublisher,
    _make_test_snapshot,
    conventions,
)


def test_execute_review_run_builds_prompt_then_publishes_model_output() -> None:
    calls: list[str] = []

    class Processor:
        async def prepare(self, run_id: UUID) -> GeneratedConventions:
            assert run_id == RUN_ID
            calls.append("diff-and-conventions")
            return conventions()

    class Repository:
        async def get_review_prompt_input(
            self, run_id: UUID, saved: GeneratedConventions
        ) -> ReviewPromptInput:
            assert run_id == RUN_ID
            assert saved == conventions()
            calls.append("stored-context")
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(ReviewRule("No print", ("app/**",), (), ("Do not print.",)),),
                agents_md=None,
                conventions=RepoConventions(("Use services.",), ("Test paths.",)),
                changed_files=(
                    ChangedFile("app/main.py", "modified", (DiffLine(4, "added", "print('x')"),)),
                ),
                omitted_files=(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            assert run_id == RUN_ID
            calls.append("provider-meta")
            return PullRequestMeta(
                "Title", None, "author", "feature", "main", (), 1, 1, 0, False, False
            )

        async def draft_review(self, *, context: ReviewContext) -> dict[str, object]:
            prompt = PromptBuilder().build(context)
            assert "<changed_files>" in prompt
            assert "print('x')" in prompt
            calls.append("model")
            return {"summary": "raw"}

    class Publisher(_AcceptingCheckpointPublisher):
        async def execute(self, run_id: UUID, raw_output: dict[str, object]) -> bool:
            assert run_id == RUN_ID
            assert raw_output == {"summary": "raw"}
            calls.append("publish")
            return True

    pipeline = ExecuteReviewRun(Processor(), Repository(), Model(), Publisher())  # type: ignore[arg-type]

    assert asyncio.run(pipeline.execute(RUN_ID)) is True
    assert calls == ["diff-and-conventions", "stored-context", "provider-meta", "model", "publish"]


def test_execute_review_run_does_not_call_model_when_processing_fails() -> None:
    class Processor:
        async def prepare(self, run_id: UUID) -> None:
            return None

    class Repository:
        async def get_review_prompt_input(self, run_id: UUID, saved: GeneratedConventions) -> None:
            raise AssertionError("no prompt read after failed processing")

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> None:
            raise AssertionError("no provider call after failed processing")

        async def draft_review(self, *, context: ReviewContext) -> dict[str, object]:
            raise AssertionError("no provider call after failed processing")

    class Publisher(_AcceptingCheckpointPublisher):
        async def execute(self, run_id: UUID, raw_output: dict[str, object]) -> bool:
            raise AssertionError("no publication after failed processing")

    pipeline = ExecuteReviewRun(Processor(), Repository(), Model(), Publisher())  # type: ignore[arg-type]

    assert asyncio.run(pipeline.execute(RUN_ID)) is False


@pytest.mark.parametrize("change_hidden_input", [False, True])
def test_execute_review_run_with_reflection_pass_filters_unsupported_findings(
    change_hidden_input: bool,
) -> None:
    model_calls = 0
    hidden_line = "x = 1"

    class Processor:
        async def prepare(self, run_id: UUID) -> GeneratedConventions:
            return conventions()

    class Repository:
        async def get_review_prompt_input(
            self, run_id: UUID, saved: GeneratedConventions
        ) -> ReviewPromptInput:
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(),
                agents_md=None,
                conventions=RepoConventions(("Use services.",), ("Test paths.",)),
                changed_files=(
                    ChangedFile("app/main.py", "modified", (DiffLine(10, "added", "query = ..."),)),
                    ChangedFile("app/omitted.py", "modified", (DiffLine(3, "added", hidden_line),)),
                ),
                omitted_files=(),
                policy_snapshot=_make_test_snapshot(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta(
                "Title", None, "author", "feature", "main", (), 1, 1, 0, False, False
            )

        async def draft_review(self, *, context: ReviewContext) -> ReviewReply:
            nonlocal model_calls
            model_calls += 1
            answer = {
                "findings": [
                    {
                        "path": "app/main.py",
                        "line": 10,
                        "start_line": None,
                        "severity": "high",
                        "category": "security",
                        "title": "SQL injection",
                        "body": "Raw query concatenation",
                        "suggestion": None,
                        "confidence": 0.9,
                        "rule_name": None,
                        "evidence_refs": [
                            {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                        ],
                    },
                    {
                        "path": "app/main.py",
                        "line": 10,
                        "start_line": None,
                        "severity": "medium",
                        "category": "correctness",
                        "title": "Hallucinated issue",
                        "body": "Nonexistent variable leak",
                        "suggestion": None,
                        "confidence": 0.7,
                        "rule_name": None,
                        "evidence_refs": [
                            {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                        ],
                    },
                ],
                "summary": {
                    "problem": "Found security flaw.",
                    "done_well": "Clean architecture.",
                    "effort": "small",
                },
            }
            fitted = replace(
                context,
                changed_files=context.changed_files[:1],
                omitted_files=("app/omitted.py",),
            )
            return ReviewReply(
                VerifiedReviewOutput(answer, incomplete_paths=("app/omitted.py",)),
                fitted,
                PromptBuilder().build_manifest(fitted, call_id=UUID(int=435), stage="review"),
            )

    from app.modules.reviews.application.store_review_output import AcceptedReviewCheckpoint

    published_output: dict[str, Any] = {}
    checkpointed_candidates: list[str] = []
    checkpointed_output: dict[str, object] | None = None
    checkpointed_fitted_context: dict[str, object] | None = None
    accepted_call_id: UUID | None = None
    verifier_attempts = 0
    publish_calls = 0

    class Publisher:
        async def resume_finalized(self, run_id: UUID) -> bool | None:
            return None

        async def checkpoint_candidates(
            self,
            run_id: UUID,
            raw_output: Mapping[str, object],
            candidate_ids: tuple[str, ...],
            **_: object,
        ) -> bool:
            nonlocal checkpointed_output, checkpointed_fitted_context, accepted_call_id
            assert run_id == RUN_ID
            assert len(raw_output["findings"]) == 2  # type: ignore[arg-type]
            if checkpointed_output is None:
                checkpointed_output = dict(raw_output)
                fitted_context = _["fitted_context"]
                assert isinstance(fitted_context, dict)
                checkpointed_fitted_context = fitted_context
                call_id = _["accepted_call_id"]
                assert isinstance(call_id, UUID)
                accepted_call_id = call_id
                checkpointed_candidates.extend(candidate_ids)
            else:
                assert candidate_ids == tuple(checkpointed_candidates)
                if change_hidden_input:
                    assert _["fitted_context"] != checkpointed_fitted_context
                else:
                    assert _["fitted_context"] == checkpointed_fitted_context
                assert _["incomplete_paths"] == ("app/omitted.py",)
            return True

        async def load_accepted_output(self, run_id: UUID) -> AcceptedReviewCheckpoint | None:
            if checkpointed_output is None:
                return None
            assert checkpointed_fitted_context is not None
            return AcceptedReviewCheckpoint(
                checkpointed_output,
                accepted_call_id,
                None,
                ("app/omitted.py",),
                1,
                checkpointed_fitted_context,
            )

        async def execute(
            self, run_id: UUID, raw_output: Mapping[str, object] | str | bytes
        ) -> bool:
            nonlocal published_output, publish_calls
            publish_calls += 1
            published_output = dict(raw_output) if isinstance(raw_output, Mapping) else {}
            return True

    class CheckpointVerifierModel(FakeVerifierModel):
        async def verify(
            self, *, system_prompt: str, user_prompt: str, **kwargs: object
        ) -> Mapping[str, Any]:
            nonlocal verifier_attempts
            verifier_attempts += 1
            assert len(checkpointed_candidates) == 2
            fitted = kwargs["context"]
            assert isinstance(fitted, ReviewContext)
            assert [file.path for file in fitted.changed_files] == ["app/main.py"]
            assert fitted.omitted_files == ("app/omitted.py",)
            if verifier_attempts == 1:
                raise VerificationUnavailableError("verifier unavailable")
            return await super().verify(
                system_prompt=system_prompt, user_prompt=user_prompt, **kwargs
            )

    fake_verifier_model = CheckpointVerifierModel(
        {
            "decisions": [
                {
                    "candidate_id": "cand-1",
                    "status": "supported",
                    "reason": "Direct unparameterized SQL query execution.",
                    "evidence_refs": [
                        {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                    ],
                    "requirement_refs": [],
                },
                {
                    "candidate_id": "cand-2",
                    "status": "contradicted",
                    "reason": "Variable does not exist and no leak occurs in visible context.",
                    "evidence_refs": [
                        {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                    ],
                    "requirement_refs": [],
                },
            ]
        }
    )
    reflection_pass = ReflectionPass(fake_verifier_model)
    pipeline = ExecuteReviewRun(
        Processor(),
        Repository(),
        Model(),
        Publisher(),
        reflection_pass=reflection_pass,
    )

    with pytest.raises(VerificationUnavailableError, match="verifier unavailable"):
        asyncio.run(pipeline.execute(RUN_ID))
    assert publish_calls == 0
    if change_hidden_input:
        hidden_line = "x = 2"
    success = asyncio.run(pipeline.execute(RUN_ID))
    assert success is True
    assert model_calls == (2 if change_hidden_input else 1)
    assert verifier_attempts == 2
    assert publish_calls == 1

    # Only supported candidate (SQL injection) is published!
    published_findings = published_output["findings"]
    assert len(published_findings) == 1
    assert published_findings[0]["title"] == "SQL injection"


def test_execute_review_run_with_reflection_pass_zero_findings_skips_verifier() -> None:
    class Processor:
        async def prepare(self, run_id: UUID) -> GeneratedConventions:
            return conventions()

    class Repository:
        async def get_review_prompt_input(
            self, run_id: UUID, saved: GeneratedConventions
        ) -> ReviewPromptInput:
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(),
                agents_md=None,
                conventions=RepoConventions(("Use services.",), ("Test paths.",)),
                changed_files=(
                    ChangedFile("app/main.py", "modified", (DiffLine(10, "added", "x = 1"),)),
                ),
                omitted_files=(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta(
                "Title", None, "author", "feature", "main", (), 1, 1, 0, False, False
            )

        async def draft_review(self, *, context: ReviewContext) -> dict[str, Any]:
            # Zero findings
            return {
                "findings": [],
                "summary": {
                    "problem": "No issues found.",
                    "done_well": "Clean architecture.",
                    "effort": "small",
                },
            }

    published_output: dict[str, Any] = {}

    class Publisher(_AcceptingCheckpointPublisher):
        async def execute(
            self, run_id: UUID, raw_output: Mapping[str, object] | str | bytes
        ) -> bool:
            nonlocal published_output
            published_output = dict(raw_output) if isinstance(raw_output, Mapping) else {}
            return True

    fake_verifier_model = FakeVerifierModel({"decisions": []})
    reflection_pass = ReflectionPass(fake_verifier_model)
    pipeline = ExecuteReviewRun(
        Processor(),
        Repository(),
        Model(),
        Publisher(),
        reflection_pass=reflection_pass,
    )

    success = asyncio.run(pipeline.execute(RUN_ID))
    assert success is True
    # Verifier MUST be skipped (0 calls)
    assert fake_verifier_model.call_count == 0
    assert published_output["findings"] == []


def test_execute_review_run_excluded_file_does_not_reach_verifier() -> None:
    captured_verifier_prompts: list[str] = []

    class CapturingVerifierModel:
        async def verify(
            self, *, system_prompt: str, user_prompt: str, **_: object
        ) -> Mapping[str, Any]:
            captured_verifier_prompts.append(user_prompt)
            cand_ids = re.findall(r'candidate candidate_id="([^"]+)"', user_prompt)
            return {
                "decisions": [
                    {
                        "candidate_id": cand_id,
                        "status": "supported",
                        "reason": "OK",
                        "evidence_refs": [
                            {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                        ],
                        "requirement_refs": [],
                    }
                    for cand_id in cand_ids
                ]
            }

    class ContextFilter:
        diff_old_sha: str | None = None
        head_sha: str | None = None
        snapshot_for_llm: PolicySnapshot | None = None
        payload: ReviewContextPayload | None = None
        ignored_file_paths: frozenset[str] = frozenset()
        binary_file_paths: frozenset[str] = frozenset()

        def excluded(self, path: str) -> bool:
            return path == "app/secret_credentials.env"

    class Processor:
        async def prepare(self, run_id: UUID) -> GeneratedConventions:
            return conventions()

    class Repository:
        async def get_review_prompt_input(
            self, run_id: UUID, saved: GeneratedConventions
        ) -> ReviewPromptInput:
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(),
                agents_md=None,
                conventions=RepoConventions(("Use services.",), ("Test paths.",)),
                changed_files=(
                    ChangedFile("app/main.py", "modified", (DiffLine(10, "added", "x = 1"),)),
                    ChangedFile(
                        "app/secret_credentials.env",
                        "added",
                        (DiffLine(1, "added", "SECRET=supersecret"),),
                    ),
                ),
                omitted_files=("app/secret_credentials.env",),
                policy_snapshot=_make_test_snapshot(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta(
                "Title", None, "author", "feature", "main", (), 1, 1, 0, False, False
            )

        async def draft_review(self, *, context: ReviewContext) -> dict[str, Any]:
            # Ensure reviewer context never got the excluded file
            assert not any(f.path == "app/secret_credentials.env" for f in context.changed_files)
            assert "app/secret_credentials.env" not in context.omitted_files
            return {
                "findings": [
                    {
                        "path": "app/main.py",
                        "line": 10,
                        "start_line": None,
                        "severity": "high",
                        "category": "security",
                        "title": "Finding on main.py",
                        "body": "Issue description",
                        "suggestion": None,
                        "confidence": 0.9,
                        "rule_name": None,
                        "evidence_refs": [
                            {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                        ],
                    }
                ],
                "summary": {"problem": "Issue", "done_well": "OK", "effort": "small"},
            }

    class Publisher(_AcceptingCheckpointPublisher):
        async def execute(self, run_id: UUID, raw_output: Any) -> bool:
            return True

    pipeline = ExecuteReviewRun(
        Processor(),
        Repository(),
        Model(),
        Publisher(),
        context_filter=ContextFilter(),
        reflection_pass=ReflectionPass(CapturingVerifierModel()),
    )

    success = asyncio.run(pipeline.execute(RUN_ID))
    assert success is True
    assert len(captured_verifier_prompts) == 1
    # Excluded file must never appear in verifier prompt
    assert "secret_credentials.env" not in captured_verifier_prompts[0]
    assert "supersecret" not in captured_verifier_prompts[0]


def test_execute_review_fail_closed_when_snapshot_present_without_reflection_pass() -> None:
    class Processor:
        async def prepare(self, run_id: UUID) -> GeneratedConventions:
            return conventions()

    class Repository:
        async def get_review_prompt_input(
            self, run_id: UUID, saved: GeneratedConventions
        ) -> ReviewPromptInput:
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(),
                agents_md=None,
                conventions=RepoConventions((), ()),
                changed_files=(
                    ChangedFile("app/main.py", "modified", (DiffLine(1, "added", "x = 1"),)),
                ),
                omitted_files=(),
                policy_snapshot=_make_test_snapshot(),
            )

    class Model:
        def __init__(self) -> None:
            self.draft_calls = 0

        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("Title", None, "u", "b", "m", (), 1, 1, 0, False, False)

        async def draft_review(self, *, context: ReviewContext) -> dict[str, Any]:
            self.draft_calls += 1
            return {"findings": [], "summary": {"problem": "p", "done_well": "d", "effort": "none"}}

    class Publisher(_AcceptingCheckpointPublisher):
        def __init__(self) -> None:
            self.publish_calls = 0

        async def execute(self, run_id: UUID, raw_output: Any) -> bool:
            self.publish_calls += 1
            return True

    model = Model()
    publisher = Publisher()
    pipeline = ExecuteReviewRun(
        Processor(),
        Repository(),
        model,
        publisher,
        reflection_pass=None,  # Missing reflection_pass with snapshot present
    )

    with pytest.raises(RunFailure) as exc_info:
        asyncio.run(pipeline.execute(RUN_ID))
    failure = classify_failure(exc_info.value)
    assert failure.error_code == "internal_error"
    assert not isinstance(exc_info.value, PolicyError)
    assert "Reflection pass is required" in failure.message
    assert failure_reason(failure.error_code) == "Внутренняя ошибка сервиса."
    assert model.draft_calls == 0
    assert publisher.publish_calls == 0


def test_execute_review_fail_closed_when_snapshot_not_ready() -> None:
    class Processor:
        async def prepare(self, run_id: UUID) -> GeneratedConventions:
            return conventions()

    class Repository:
        async def get_review_prompt_input(
            self, run_id: UUID, saved: GeneratedConventions
        ) -> ReviewPromptInput:
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(),
                agents_md=None,
                conventions=RepoConventions((), ()),
                changed_files=(
                    ChangedFile("app/main.py", "modified", (DiffLine(1, "added", "x = 1"),)),
                ),
                omitted_files=(),
                policy_snapshot=_make_test_snapshot(is_ready=False),  # Incomplete bindings
            )

    class Model:
        def __init__(self) -> None:
            self.draft_calls = 0

        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("Title", None, "u", "b", "m", (), 1, 1, 0, False, False)

        async def draft_review(self, *, context: ReviewContext) -> dict[str, Any]:
            self.draft_calls += 1
            return {"findings": [], "summary": {"problem": "p", "done_well": "d", "effort": "none"}}

    class Publisher(_AcceptingCheckpointPublisher):
        def __init__(self) -> None:
            self.publish_calls = 0

        async def execute(self, run_id: UUID, raw_output: Any) -> bool:
            self.publish_calls += 1
            return True

    model = Model()
    publisher = Publisher()
    fake_verifier_model = FakeVerifierModel({"decisions": []})
    pipeline = ExecuteReviewRun(
        Processor(),
        Repository(),
        model,
        publisher,
        reflection_pass=ReflectionPass(fake_verifier_model),
    )

    with pytest.raises(PolicyError) as exc_info:
        asyncio.run(pipeline.execute(RUN_ID))
    assert exc_info.value.code == PolicyErrorCode.SNAPSHOT_INTEGRITY_ERROR
    assert "Policy snapshot is not ready" in exc_info.value.message
    failure = classify_failure(exc_info.value)
    assert failure.error_code == "policy_snapshot_integrity_error"
    assert failure_reason(failure.error_code) == "Снимок правил прогона повреждён или противоречив."
    assert model.draft_calls == 0
    assert fake_verifier_model.call_count == 0
    assert publisher.publish_calls == 0


def test_execute_review_summary_cleansed_when_all_candidates_rejected() -> None:
    class Processor:
        async def prepare(self, run_id: UUID) -> GeneratedConventions:
            return conventions()

    class Repository:
        async def get_review_prompt_input(
            self, run_id: UUID, saved: GeneratedConventions
        ) -> ReviewPromptInput:
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(),
                agents_md=None,
                conventions=RepoConventions((), ()),
                changed_files=(
                    ChangedFile("app/main.py", "modified", (DiffLine(10, "added", "x = 1"),)),
                ),
                omitted_files=(),
                policy_snapshot=_make_test_snapshot(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("Title", None, "u", "b", "m", (), 1, 1, 0, False, False)

        async def draft_review(self, *, context: ReviewContext) -> dict[str, Any]:
            return {
                "findings": [
                    {
                        "path": "app/main.py",
                        "line": 10,
                        "start_line": None,
                        "severity": "high",
                        "category": "security",
                        "title": "Imagined SQL injection",
                        "body": "Hallucinated issue body",
                        "suggestion": None,
                        "confidence": 0.8,
                        "rule_name": None,
                        "evidence_refs": [
                            {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                        ],
                    }
                ],
                "summary": {
                    "problem": "Severe security flaw found in SQL construction.",
                    "done_well": "Good code style and structure.",
                    "effort": "large",
                },
            }

    published_output: dict[str, Any] = {}

    class Publisher(_AcceptingCheckpointPublisher):
        async def execute(self, run_id: UUID, raw_output: Any) -> bool:
            nonlocal published_output
            published_output = dict(raw_output)
            return True

    fake_verifier_model = FakeVerifierModel(
        {
            "decisions": [
                {
                    "candidate_id": "cand-1",
                    "status": "contradicted",
                    "reason": "Variable is an integer constant, cannot inject SQL.",
                    "evidence_refs": [
                        {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                    ],
                    "requirement_refs": [],
                }
            ]
        }
    )
    pipeline = ExecuteReviewRun(
        Processor(),
        Repository(),
        Model(),
        Publisher(),
        reflection_pass=ReflectionPass(fake_verifier_model),
    )

    success = asyncio.run(pipeline.execute(RUN_ID))
    assert success is True
    assert published_output["findings"] == []
    # Summary problem must be cleansed of hallucinated defects!
    summary = published_output["summary"]
    assert "Severe security flaw" not in summary["problem"]
    assert "No verified issues were found" in summary["problem"]
    assert (
        summary["done_well"]
        == "Code analysis and policy verification were completed across all evaluated changes."
    )
    assert summary["effort"] == "none"


def test_execute_review_json_rules_compatibility_with_reflection_pass() -> None:
    class Processor:
        async def prepare(self, run_id: UUID) -> GeneratedConventions:
            return conventions()

    class Repository:
        async def get_review_prompt_input(
            self, run_id: UUID, saved: GeneratedConventions
        ) -> ReviewPromptInput:
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(ReviewRule("No print", ("app/**",), (), ("Do not print.",)),),
                agents_md=None,
                conventions=RepoConventions((), ()),
                changed_files=(
                    ChangedFile("app/main.py", "modified", (DiffLine(5, "added", "print(1)"),)),
                ),
                omitted_files=(),
                policy_snapshot=None,  # Legacy JSON rules mode without snapshot
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("Title", None, "u", "b", "m", (), 1, 1, 0, False, False)

        async def draft_review(self, *, context: ReviewContext) -> dict[str, Any]:
            # Legacy v1 model output with rule_name="No print" and NO evidence_refs
            return {
                "findings": [
                    {
                        "path": "app/main.py",
                        "line": 5,
                        "start_line": None,
                        "severity": "medium",
                        "category": "readability",
                        "title": "Disallowed print",
                        "body": (
                            "According to custom instructions in 'No print': Print statement found."
                        ),
                        "suggestion": None,
                        "confidence": 0.95,
                        "rule_name": "No print",
                    }
                ],
                "summary": {
                    "problem": "Print statement found.",
                    "done_well": "Clean.",
                    "effort": "small",
                },
            }

    published_output: dict[str, Any] = {}

    class Publisher(_AcceptingCheckpointPublisher):
        async def execute(self, run_id: UUID, raw_output: Any) -> bool:
            nonlocal published_output
            published_output = dict(raw_output)
            return True

    verifier_call_count = 0

    class TrackingVerifierModel:
        async def verify(
            self, *, system_prompt: str, user_prompt: str, **_: object
        ) -> Mapping[str, Any]:
            nonlocal verifier_call_count
            verifier_call_count += 1
            return {"decisions": []}

    pipeline = ExecuteReviewRun(
        Processor(),
        Repository(),
        Model(),
        Publisher(),
        reflection_pass=ReflectionPass(TrackingVerifierModel()),
    )

    # Legacy run without snapshot must bypass verifier and publish without crashing
    success = asyncio.run(pipeline.execute(RUN_ID))
    assert success is True
    assert verifier_call_count == 0
    assert len(published_output["findings"]) == 1
    assert published_output["findings"][0]["title"] == "Disallowed print"
    assert published_output["findings"][0]["rule_name"] == "No print"


@pytest.mark.parametrize(
    "verifier_exc",
    [
        VerificationUnavailableError("Verifier downstream failure"),
        VerificationInvalidOutputError("Verifier schema failure"),
        RunFailure("verification_context_overflow", "Tokens exceeded"),
        RunFailure("verification_deadline_exceeded", "Time limit reached"),
    ],
)
def test_execute_review_verifier_failure_prevents_publication(verifier_exc: Exception) -> None:
    class FailingVerifierModel:
        async def verify(
            self, *, system_prompt: str, user_prompt: str, **_: object
        ) -> Mapping[str, Any]:
            raise verifier_exc

    class Processor:
        async def prepare(self, run_id: UUID) -> GeneratedConventions:
            return conventions()

    class Repository:
        async def get_review_prompt_input(
            self, run_id: UUID, saved: GeneratedConventions
        ) -> ReviewPromptInput:
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(),
                agents_md=None,
                conventions=RepoConventions((), ()),
                changed_files=(
                    ChangedFile("app/main.py", "modified", (DiffLine(10, "added", "x = 1"),)),
                ),
                omitted_files=(),
                policy_snapshot=_make_test_snapshot(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("Title", None, "u", "b", "m", (), 1, 1, 0, False, False)

        async def draft_review(self, *, context: ReviewContext) -> dict[str, Any]:
            return {
                "findings": [
                    {
                        "path": "app/main.py",
                        "line": 10,
                        "start_line": None,
                        "severity": "high",
                        "category": "security",
                        "title": "Finding 1",
                        "body": "Body",
                        "suggestion": None,
                        "confidence": 0.9,
                        "rule_name": None,
                        "evidence_refs": [
                            {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                        ],
                    }
                ],
                "summary": {"problem": "Issue found.", "done_well": "Clean.", "effort": "small"},
            }

    publish_called = False

    class Publisher(_AcceptingCheckpointPublisher):
        async def execute(self, run_id: UUID, raw_output: Any) -> bool:
            nonlocal publish_called
            publish_called = True
            return True

    pipeline = ExecuteReviewRun(
        Processor(),
        Repository(),
        Model(),
        Publisher(),
        reflection_pass=ReflectionPass(FailingVerifierModel()),
    )

    with pytest.raises(type(verifier_exc)):
        asyncio.run(pipeline.execute(RUN_ID))

    assert publish_called is False


def test_execute_review_candidate_count_limit() -> None:
    from app.modules.reviews.application.review_output import InvalidReviewOutput

    class Processor:
        async def prepare(self, run_id: UUID) -> GeneratedConventions:
            return conventions()

    class Repository:
        async def get_review_prompt_input(
            self, run_id: UUID, saved: GeneratedConventions
        ) -> ReviewPromptInput:
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(),
                agents_md=None,
                conventions=RepoConventions((), ()),
                changed_files=(
                    ChangedFile("app/main.py", "modified", (DiffLine(10, "added", "x = 1"),)),
                ),
                omitted_files=(),
                policy_snapshot=_make_test_snapshot(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("Title", None, "u", "b", "m", (), 1, 1, 0, False, False)

        async def draft_review(self, *, context: ReviewContext) -> dict[str, Any]:
            # 11 candidates (exceeds limit of 10)
            return {
                "findings": [
                    {
                        "path": "app/main.py",
                        "line": 10,
                        "start_line": None,
                        "severity": "low",
                        "category": "style",
                        "title": f"Finding {i}",
                        "body": "Body",
                        "suggestion": None,
                        "confidence": 0.8,
                        "rule_name": None,
                        "evidence_refs": [
                            {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                        ],
                    }
                    for i in range(11)
                ],
                "summary": {"problem": "Issues.", "done_well": "Clean.", "effort": "medium"},
            }

    publish_called = False

    class Publisher(_AcceptingCheckpointPublisher):
        async def execute(self, run_id: UUID, raw_output: Any) -> bool:
            nonlocal publish_called
            publish_called = True
            return True

    pipeline = ExecuteReviewRun(
        Processor(),
        Repository(),
        Model(),
        Publisher(),
        reflection_pass=ReflectionPass(FakeVerifierModel({"decisions": []})),
    )

    with pytest.raises(InvalidReviewOutput, match="maximum of 10"):
        asyncio.run(pipeline.execute(RUN_ID))

    assert publish_called is False


def test_execute_review_summary_cleansed_when_partially_rejected() -> None:
    class Processor:
        async def prepare(self, run_id: UUID) -> GeneratedConventions:
            return conventions()

    class Repository:
        async def get_review_prompt_input(
            self, run_id: UUID, saved: GeneratedConventions
        ) -> ReviewPromptInput:
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(),
                agents_md=None,
                conventions=RepoConventions((), ()),
                changed_files=(
                    ChangedFile("app/main.py", "modified", (DiffLine(10, "added", "x = 1"),)),
                ),
                omitted_files=(),
                policy_snapshot=_make_test_snapshot(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("Title", None, "u", "b", "m", (), 1, 1, 0, False, False)

        async def draft_review(self, *, context: ReviewContext) -> dict[str, Any]:
            return {
                "findings": [
                    {
                        "path": "app/main.py",
                        "line": 10,
                        "start_line": None,
                        "severity": "critical",
                        "category": "security",
                        "title": "Critical flaw",
                        "body": "Body 1",
                        "suggestion": None,
                        "confidence": 0.9,
                        "rule_name": None,
                        "evidence_refs": [
                            {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                        ],
                    },
                    {
                        "path": "app/main.py",
                        "line": 10,
                        "start_line": None,
                        "severity": "medium",
                        "category": "correctness",
                        "title": "Medium flaw",
                        "body": "Body 2",
                        "suggestion": None,
                        "confidence": 0.8,
                        "rule_name": None,
                        "evidence_refs": [
                            {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                        ],
                    },
                ],
                "summary": {
                    "problem": "Severe critical vulnerability found.",
                    "done_well": "Well documented code.",
                    "effort": "large",
                },
            }

    published_output: dict[str, Any] = {}

    class Publisher(_AcceptingCheckpointPublisher):
        async def execute(self, run_id: UUID, raw_output: Any) -> bool:
            nonlocal published_output
            published_output = dict(raw_output)
            return True

    fake_verifier_model = FakeVerifierModel(
        {
            "decisions": [
                {
                    "candidate_id": "c-1",
                    "status": "contradicted",
                    "reason": "Not a critical flaw.",
                    "evidence_refs": [
                        {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                    ],
                    "requirement_refs": [],
                },
                {
                    "candidate_id": "c-2",
                    "status": "supported",
                    "reason": "Confirmed correctness flaw.",
                    "evidence_refs": [
                        {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                    ],
                    "requirement_refs": [],
                },
            ]
        }
    )

    pipeline = ExecuteReviewRun(
        Processor(),
        Repository(),
        Model(),
        Publisher(),
        reflection_pass=ReflectionPass(fake_verifier_model),
    )

    success = asyncio.run(pipeline.execute(RUN_ID))
    assert success is True
    assert len(published_output["findings"]) == 1
    assert published_output["findings"][0]["title"] == "Medium flaw"

    summary = published_output["summary"]
    # Severe vulnerability text was cleansed
    assert "Severe critical vulnerability" not in summary["problem"]
    assert "Identified 1 verified issue (correctness)" in summary["problem"]
    # Exactly one sentence (no internal period)
    assert summary["problem"].count(".") == 1
    # Effort is small/medium based on remaining finding
    assert summary["effort"] == "small"
    # Done well was cleansed of unverified praise
    assert (
        summary["done_well"]
        == "Code analysis and policy verification were completed across all evaluated changes."
    )


def test_execute_review_wraps_candidate_validation_error_in_invalid_review_output() -> None:
    class Processor:
        async def prepare(self, run_id: UUID) -> GeneratedConventions:
            return conventions()

    class Repository:
        async def get_review_prompt_input(
            self, run_id: UUID, saved: GeneratedConventions
        ) -> ReviewPromptInput:
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(),
                agents_md=None,
                conventions=RepoConventions((), ()),
                changed_files=(
                    ChangedFile("app/main.py", "modified", (DiffLine(10, "added", "x = 1"),)),
                ),
                omitted_files=(),
                policy_snapshot=_make_test_snapshot(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("Title", None, "u", "b", "m", (), 1, 1, 0, False, False)

        async def draft_review(self, *, context: ReviewContext) -> dict[str, Any]:
            # Invalid candidate finding: confidence 1.5 exceeds 1.0 limit
            return {
                "findings": [
                    {
                        "path": "app/main.py",
                        "line": 10,
                        "start_line": None,
                        "severity": "high",
                        "category": "security",
                        "title": "Finding 1",
                        "body": "Body",
                        "suggestion": None,
                        "confidence": 1.5,
                        "rule_name": None,
                        "evidence_refs": [
                            {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                        ],
                    }
                ],
                "summary": {"problem": "Issue.", "done_well": "OK.", "effort": "small"},
            }

    class Publisher(_AcceptingCheckpointPublisher):
        async def execute(self, run_id: UUID, raw_output: Any) -> bool:
            return True

    pipeline = ExecuteReviewRun(
        Processor(),
        Repository(),
        Model(),
        Publisher(),
        reflection_pass=ReflectionPass(FakeVerifierModel({"decisions": []})),
    )

    with pytest.raises(InvalidReviewOutput, match="Malformed candidate finding at index 0"):
        asyncio.run(pipeline.execute(RUN_ID))


@pytest.mark.parametrize(
    ("severities_categories", "expected_effort", "expected_problem_part"),
    [
        # critical -> large, multiple findings -> plural "issues" with sorted categories
        (
            [("critical", "security"), ("high", "correctness")],
            "large",
            "Identified 2 verified issues (correctness, security)",
        ),
        # high -> medium, single finding -> singular "issue"
        (
            [("high", "performance")],
            "medium",
            "Identified 1 verified issue (performance)",
        ),
        # info -> none, single finding -> singular "issue"
        (
            [("info", "readability")],
            "none",
            "Identified 1 verified issue (readability)",
        ),
    ],
)
def test_execute_review_summary_cleansing_effort_categories_and_plural(
    severities_categories: list[tuple[str, str]],
    expected_effort: str,
    expected_problem_part: str,
) -> None:
    class Processor:
        async def prepare(self, run_id: UUID) -> GeneratedConventions:
            return conventions()

    class Repository:
        async def get_review_prompt_input(
            self, run_id: UUID, saved: GeneratedConventions
        ) -> ReviewPromptInput:
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(),
                agents_md=None,
                conventions=RepoConventions((), ()),
                changed_files=(
                    ChangedFile("app/main.py", "modified", (DiffLine(10, "added", "x = 1"),)),
                ),
                omitted_files=(),
                policy_snapshot=_make_test_snapshot(),
            )

    findings_list = [
        # One finding that will be rejected to trigger cleansing
        {
            "path": "app/main.py",
            "line": 10,
            "start_line": None,
            "severity": "medium",
            "category": "readability",
            "title": "Rejected flaw",
            "body": "Body reject",
            "suggestion": None,
            "confidence": 0.8,
            "rule_name": None,
            "evidence_refs": [{"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}],
        }
    ]
    for idx, (sev, cat) in enumerate(severities_categories, start=1):
        findings_list.append(
            {
                "path": "app/main.py",
                "line": 10,
                "start_line": None,
                "severity": sev,
                "category": cat,
                "title": f"Supported flaw {idx}",
                "body": f"Body {idx}",
                "suggestion": None,
                "confidence": 0.8,
                "rule_name": None,
                "evidence_refs": [{"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}],
            }
        )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("Title", None, "u", "b", "m", (), 1, 1, 0, False, False)

        async def draft_review(self, *, context: ReviewContext) -> dict[str, Any]:
            return {
                "findings": findings_list,
                "summary": {
                    "problem": "Severe flaw.",
                    "done_well": "Model praise.",
                    "effort": "large",
                },
            }

    published_output: dict[str, Any] = {}

    class Publisher(_AcceptingCheckpointPublisher):
        async def execute(self, run_id: UUID, raw_output: Any) -> bool:
            nonlocal published_output
            published_output = dict(raw_output)
            return True

    class DynamicVerifierModel:
        async def verify(
            self, *, system_prompt: str, user_prompt: str, **_: object
        ) -> Mapping[str, Any]:
            import re

            cand_ids = re.findall(r'<candidate candidate_id="([^"]+)"', user_prompt)
            decisions = [
                {
                    "candidate_id": cand_ids[0],
                    "status": "contradicted",
                    "reason": "Not valid",
                    "evidence_refs": [
                        {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                    ],
                    "requirement_refs": [],
                }
            ]
            for cid in cand_ids[1:]:
                decisions.append(
                    {
                        "candidate_id": cid,
                        "status": "supported",
                        "reason": "Confirmed",
                        "evidence_refs": [
                            {"block_id": MAIN_BLOCK_ID, "start_line": 10, "end_line": 10}
                        ],
                        "requirement_refs": [],
                    }
                )
            return {"decisions": decisions}

    pipeline = ExecuteReviewRun(
        Processor(),
        Repository(),
        Model(),
        Publisher(),
        reflection_pass=ReflectionPass(DynamicVerifierModel()),
    )

    success = asyncio.run(pipeline.execute(RUN_ID))
    assert success is True
    summary = published_output["summary"]
    assert expected_problem_part in summary["problem"]
    assert summary["effort"] == expected_effort
    assert (
        summary["done_well"]
        == "Code analysis and policy verification were completed across all evaluated changes."
    )


def test_execute_review_missing_evidence_refs_not_double_wrapped() -> None:
    class Processor:
        async def prepare(self, run_id: UUID) -> GeneratedConventions:
            return conventions()

    class Repository:
        async def get_review_prompt_input(
            self, run_id: UUID, saved: GeneratedConventions
        ) -> ReviewPromptInput:
            return ReviewPromptInput(
                system="Review carefully.",
                rules=(),
                agents_md=None,
                conventions=RepoConventions((), ()),
                changed_files=(
                    ChangedFile("app/main.py", "modified", (DiffLine(10, "added", "x = 1"),)),
                ),
                omitted_files=(),
                policy_snapshot=_make_test_snapshot(),
            )

    class Model:
        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
            return PullRequestMeta("Title", None, "u", "b", "m", (), 1, 1, 0, False, False)

        async def draft_review(self, *, context: ReviewContext) -> dict[str, Any]:
            return {
                "findings": [
                    {
                        "path": "app/main.py",
                        "line": 10,
                        "severity": "critical",
                        "category": "security",
                        "title": "SQL Injection",
                        "body": "Raw query used",
                        "confidence": 0.9,
                        # missing evidence_refs
                    }
                ],
                "summary": {"problem": "p", "done_well": "d", "effort": "none"},
            }

    class Publisher(_AcceptingCheckpointPublisher):
        async def execute(self, run_id: UUID, raw_output: Any) -> bool:
            return True

    pipeline = ExecuteReviewRun(
        Processor(),
        Repository(),
        Model(),
        Publisher(),
        reflection_pass=ReflectionPass(FakeVerifierModel({"decisions": []})),
    )

    with pytest.raises(InvalidReviewOutput) as exc_info:
        asyncio.run(pipeline.execute(RUN_ID))
    # Must NOT have nested "Malformed candidate finding at index 0: Candidate finding at index 0..."
    assert str(exc_info.value) == "Candidate finding at index 0 missing required evidence_refs"
