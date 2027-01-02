"""Compose the durable inputs, model request, and review publication for one run."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
from typing import Protocol, cast
from uuid import UUID

from pydantic import TypeAdapter, ValidationError

from app.modules.reviews.application.change_summary import (
    ChangeSummaryModel,
    ChangeSummaryRequest,
)
from app.modules.reviews.application.claim_verifier import ClaimSyntaxInspector
from app.modules.reviews.application.conventions import GeneratedConventions
from app.modules.reviews.application.findings_post_processor import (
    FindingsPostProcessor,
    ProcessedFinding,
)
from app.modules.reviews.application.llm import LlmCallFailed, LlmErrorCode
from app.modules.reviews.application.policy_errors import PolicyError, PolicyErrorCode
from app.modules.reviews.application.policy_snapshot import CallManifest, PolicySnapshot
from app.modules.reviews.application.prompt_budget import (
    token_counter_for,
    validate_execution_profile_versions,
)
from app.modules.reviews.application.prompt_builder import (
    ChangedFile,
    DiffLine,
    FileStatus,
    LineType,
    PromptBuilder,
    PullRequestMeta,
    RepoConventions,
    ReviewContext,
    ReviewRule,
)
from app.modules.reviews.application.rag_index import has_retrieved_section
from app.modules.reviews.application.reflection_pass import (
    CandidateFindingItem,
    ReflectionPass,
    VerificationRecord,
    filter_verified_candidates,
    verify_verifier_mandatory_budget,
)
from app.modules.reviews.application.review_context import (
    ContextBlock,
    ContextLevel,
    NoReviewableText,
    RetrievedBlock,
    ReviewContextPayload,
    SummaryOnlyReview,
    snapshot_block,
    snapshot_retrieved,
)
from app.modules.reviews.application.review_output import (
    DroppedCandidateRecord,
    FindingVerdict,
    InvalidReviewOutput,
    NoModelAnswer,
    ReviewFinding,
    ReviewFindingV2,
    ReviewOutputHandler,
    VerifiedReviewOutput,
    incomplete_review_paths,
    validate_v2_attribution,
    validate_v2_coordinates,
)
from app.modules.reviews.application.review_path import ReviewBinding, snapshot_for_review
from app.modules.reviews.application.run_failures import RunFailure, classify_failure
from app.modules.reviews.application.store_review_output import (
    AcceptedReviewCheckpoint,
)
from app.modules.reviews.application.verdict import SeverityThresholdValue

_LOGGER = logging.getLogger(__name__)
# R2: the payload levels shown as excerpts; L1 is the changed files themselves.
_EXCERPT_LEVELS = frozenset({ContextLevel.L2, ContextLevel.L3, ContextLevel.L4})
_PR_META_ADAPTER = TypeAdapter(PullRequestMeta)


class _CheckpointRejected(Exception):
    """The run claim changed while the reviewer was outside the transaction."""


def verifier_candidate_id(index: int, finding: ReviewFindingV2) -> str:
    """SHA-256 hex of the raw-list index and the validated finding.

    The verifier prompt prints this id, so the same findings render the same user
    message. The hex digest is 64 characters, the schema maximum. ``call_id`` stays
    a random uuid; it is not part of that message.
    """
    payload = {"index": index, "finding": finding.model_dump(mode="json")}
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SnapshotExcerpts:
    """What a review prompt shows of a context payload."""

    context_blocks: tuple[ContextBlock, ...]
    retrieved: tuple[RetrievedBlock, ...]
    excluded_files: int


def snapshot_excerpts(
    payload: ReviewContextPayload, *, retrieved_section: bool
) -> SnapshotExcerpts:
    """Map a payload to the prompt input: every excerpt by the id the prompt, the manifest
    and the evidence share. The retrieved blocks follow the bound prompt version."""
    return SnapshotExcerpts(
        context_blocks=tuple(
            snapshot_block(block) for block in payload.blocks if block.level in _EXCERPT_LEVELS
        ),
        retrieved=tuple(snapshot_retrieved(block) for block in payload.retrieved)
        if retrieved_section
        else (),
        # P6-4: the ignored files stay counted, never named (RULES_FORMAT_SPEC §5.3).
        excluded_files=payload.ignored_files,
    )


@dataclass(frozen=True)
class ReviewPromptInput:
    """All persisted, revision-pinned data required for a model prompt."""

    system: str
    rules: tuple[ReviewRule, ...]
    agents_md: str | None
    conventions: RepoConventions
    changed_files: tuple[ChangedFile, ...]
    omitted_files: tuple[str, ...]
    policy_snapshot: PolicySnapshot | None = None
    severity_threshold: SeverityThresholdValue = "all"
    # The review prompt the run pinned; None for a source that reads no pin (tests, eval).
    review_binding: ReviewBinding | None = None


@dataclass(frozen=True)
class ReviewReply:
    """A snapshot-path answer with what its call was given (R10, T-a).

    The review adapter is the only fit point: ``context`` is the fitted context the
    accepted call was sent with and ``manifest`` that call's manifest (base, repair or
    fallback), which attribution and the verifier check against.
    """

    output: Mapping[str, object]
    context: ReviewContext
    manifest: CallManifest


def build_deterministic_summary(
    final_findings: Sequence[ReviewFinding | ReviewFindingV2],
    *,
    below_threshold_count: int = 0,
) -> dict[str, object]:
    """Construct intermediate cleansed ReviewSummary before StoreReviewOutput finalization.

    Raw model summary is never published under any circumstances (CVS §8.2). The final
    author-facing scope/coverage summary comes from ``summary_from_result`` at storage time.
    """
    done_well = "Code analysis and policy verification were completed across all evaluated changes."

    if not final_findings:
        if below_threshold_count > 0:
            problem = (
                f"No verified issues meeting the severity threshold were found "
                f"({below_threshold_count} below threshold)."
            )
        else:
            problem = "No verified issues were found in the evaluated changes."
        effort = "none"
    else:
        severities = {f.severity for f in final_findings}
        if "critical" in severities:
            effort = "large"
        elif "high" in severities:
            effort = "medium"
        elif "medium" in severities or "low" in severities:
            effort = "small"
        else:
            effort = "none"

        categories = sorted({f.category for f in final_findings})
        cat_desc = ", ".join(categories)
        issue_word = "issue" if len(final_findings) == 1 else "issues"
        problem = (
            f"Identified {len(final_findings)} verified {issue_word} ({cat_desc}) "
            "in the reviewed changes."
        )

    return {
        "problem": problem,
        "done_well": done_well,
        "effort": effort,
    }


class ReviewPromptRepository(Protocol):
    """Read the immutable review context after diff and conventions are durable."""

    async def get_review_prompt_input(
        self, run_id: UUID, conventions: GeneratedConventions
    ) -> ReviewPromptInput | None: ...


class PullRequestMetaSource(Protocol):
    """Provider-neutral pull request metadata, including the commit context (#11)."""

    async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta | None: ...


class ReviewModel(PullRequestMetaSource, Protocol):
    """Request the review findings from the configured provider.

    ``draft_review`` receives the immutable context, not a rendered string: the LLM
    gateway (#33) fits it to its model's token budget, renders it with
    ``PromptBuilder`` as a system and a user message and returns the accepted JSON
    object, on the snapshot path as a ``ReviewReply`` with the fitted context and the
    accepted call's manifest. Run-attempt data (deadline, attempt, cost limit) is bound to the model
    adapter by the worker when it claims the run.
    """

    async def draft_review(
        self, *, context: ReviewContext
    ) -> Mapping[str, object] | str | bytes | ReviewReply: ...


class ReviewInputProcessor(Protocol):
    async def prepare(self, run_id: UUID) -> GeneratedConventions | bool | None: ...


class ReviewContextFilter(Protocol):
    """Which paths the policy stage of this attempt withheld from model inputs.

    It also hands over the attempt's policy snapshot, which it gives only to a run that
    takes the snapshot path.
    """

    @property
    def diff_old_sha(self) -> str | None: ...

    @property
    def head_sha(self) -> str | None: ...

    @property
    def snapshot_for_llm(self) -> PolicySnapshot | None: ...

    @property
    def payload(self) -> ReviewContextPayload | None: ...

    @property
    def ignored_file_paths(self) -> frozenset[str]:
        """Names of changed files of proven identity whose text the policy withholds.

        A mask, a built-in exclusion or the generated marker excluded them; an anchor on
        one of them is ``ignored_file`` (CVS §6.2 pass 2).
        """
        ...

    @property
    def binary_file_paths(self) -> frozenset[str]:
        """Names of proven non-ignored binary changed files (CVS §6.2 pass 2)."""
        ...

    def excluded(self, path: str) -> bool: ...


class ReviewRunPublisher(ReviewOutputHandler, Protocol):
    async def resume_finalized(self, run_id: UUID) -> bool | None: ...

    async def load_accepted_output(self, run_id: UUID) -> AcceptedReviewCheckpoint | None: ...

    async def checkpoint_candidates(
        self,
        run_id: UUID,
        raw_output: Mapping[str, object],
        candidate_ids: tuple[str, ...],
        *,
        candidates: list[dict[str, object]],
        dropped: list[dict[str, object]],
        accepted_call_id: UUID | None,
        incomplete_paths: tuple[str, ...],
        fitted_context: dict[str, object],
    ) -> bool: ...


class ExecuteReviewRun:
    """Finish an ordinary run after its diff and conventions have been saved.

    Database reads are short-lived and every model/provider call occurs after
    they complete. The publisher commits checkpoints and finalization before T8.
    """

    def __init__(
        self,
        processor: ReviewInputProcessor,
        repository: ReviewPromptRepository,
        model: ReviewModel,
        publisher: ReviewRunPublisher,
        context_filter: ReviewContextFilter | None = None,
        reflection_pass: ReflectionPass | None = None,
        change_summary: ChangeSummaryModel | None = None,
        claim_syntax: ClaimSyntaxInspector | None = None,
    ) -> None:
        self._processor = processor
        self._repository = repository
        self._model = model
        self._publisher = publisher
        self._context_filter = context_filter
        self._reflection_pass = reflection_pass
        self._change_summary = change_summary
        self._claim_syntax = claim_syntax

    async def execute(self, run_id: UUID) -> bool:
        resumed = await self._publisher.resume_finalized(run_id)
        if resumed is not None:
            return resumed
        try:
            conventions = await self._processor.prepare(run_id)
        except (NoReviewableText, SummaryOnlyReview):
            # Nothing is shown to a model. Coverage none (#130 F5), no-text partial (CVS
            # §2.2) and summary-only (#313) publish the backend result.
            return await self._publisher.execute(run_id, NoModelAnswer())
        if not isinstance(conventions, GeneratedConventions):
            return False
        prompt_input = await self._prepare_prompt_input(run_id, conventions)
        meta = None if prompt_input is None else await self._model.get_pull_request_meta(run_id)
        if prompt_input is None or meta is None:
            return False
        context, meta, changed_files = self._build_review_context(prompt_input, meta)
        self._check_snapshot_budget(context)
        draft = await self._draft_or_restore_review(run_id, context, changed_files)
        if draft is None:
            return await self._publisher.execute(
                run_id, NoModelAnswer(incomplete_paths=incomplete_review_paths(changed_files, ()))
            )
        context, reviewer_manifest, model_output = draft
        model_incomplete_paths = (
            model_output.incomplete_paths if isinstance(model_output, VerifiedReviewOutput) else ()
        )
        reflected = await self._maybe_reflect(
            run_id, context, model_output, reviewer_manifest, changed_files
        )
        if reflected is None:
            return False
        final = await self._finalize_review_output(
            run_id,
            meta.title,
            context,
            reflected,
            changed_files=changed_files,
            model_incomplete_paths=model_incomplete_paths,
        )
        return await self._publisher.execute(run_id, final)

    async def _maybe_reflect(
        self,
        run_id: UUID,
        context: ReviewContext,
        model_output: Mapping[str, object] | str | bytes,
        reviewer_manifest: CallManifest | None,
        original_files: tuple[ChangedFile, ...],
    ) -> Mapping[str, object] | str | bytes | None:
        if self._reflection_pass is None or context.policy_snapshot is None:
            return model_output
        try:
            return await self._run_reflection_pass(
                model_output,
                context,
                run_id=run_id,
                reviewer_manifest=reviewer_manifest,
                original_files=original_files,
            )
        except _CheckpointRejected:
            return None

    async def _prepare_prompt_input(
        self, run_id: UUID, conventions: GeneratedConventions
    ) -> ReviewPromptInput | None:
        prompt_input = await self._repository.get_review_prompt_input(run_id, conventions)
        if prompt_input is None:
            return None
        if self._context_filter is not None and prompt_input.policy_snapshot is None:
            # Lock 1: the stage's snapshot of this attempt, None on the legacy path.
            prompt_input = replace(
                prompt_input, policy_snapshot=self._context_filter.snapshot_for_llm
            )
        if prompt_input.review_binding is not None:
            # The stage chose the path before the conventions call; checked again here, so a
            # legacy run never gets a snapshot and a snapshot-path run without a usable one
            # never reaches the model.
            prompt_input = replace(
                prompt_input,
                policy_snapshot=snapshot_for_review(
                    prompt_input.review_binding, prompt_input.policy_snapshot
                ),
            )
        return prompt_input

    def _build_review_context(
        self, prompt_input: ReviewPromptInput, meta: PullRequestMeta
    ) -> tuple[ReviewContext, PullRequestMeta, tuple[ChangedFile, ...]]:
        changed_files, omitted_files, meta = self._filter_meta_and_files(prompt_input, meta)
        retrieved_section, context_blocks, retrieved, excluded_files = self._excerpts_for_context(
            prompt_input.policy_snapshot
        )
        context = ReviewContext(
            system=prompt_input.system,
            rules=prompt_input.rules,
            agents_md=prompt_input.agents_md,
            conventions=prompt_input.conventions,
            pr_meta=meta,
            changed_files=changed_files,
            omitted_files=omitted_files,
            policy_snapshot=prompt_input.policy_snapshot,
            severity_threshold=prompt_input.severity_threshold,
            context_blocks=context_blocks,
            retrieved=retrieved,
            retrieved_section=retrieved_section,
            excluded_files=excluded_files,
        )
        return context, meta, changed_files

    def _filter_meta_and_files(
        self, prompt_input: ReviewPromptInput, meta: PullRequestMeta
    ) -> tuple[tuple[ChangedFile, ...], tuple[str, ...], PullRequestMeta]:
        changed_files, omitted_files = prompt_input.changed_files, prompt_input.omitted_files
        if self._context_filter is None:
            return changed_files, omitted_files, meta
        # An ignored file is neither shown nor named: it is dropped from both lists.
        excluded = self._context_filter.excluded
        changed_files = tuple(file for file in changed_files if not excluded(file.path))
        omitted_files = tuple(path for path in omitted_files if not excluded(path))
        if meta.diff_old_sha is None and self._context_filter.diff_old_sha is not None:
            meta = replace(meta, diff_old_sha=self._context_filter.diff_old_sha)
        if prompt_input.policy_snapshot is not None and self._context_filter.head_sha:
            # The stored diff and the excerpts were read at the head of the attempt's
            # diff map; a push after it must not relabel them (the live meta is read
            # after the conventions call). Legacy keeps the live head.
            meta = replace(meta, head_sha=self._context_filter.head_sha)
        return changed_files, omitted_files, meta

    def _excerpts_for_context(
        self, snapshot: PolicySnapshot | None
    ) -> tuple[bool, tuple[ContextBlock, ...], tuple[RetrievedBlock, ...], int]:
        if snapshot is None:
            return False, (), (), 0
        # The section follows the bound prompt version, not the payload: a failed build
        # shows it empty.
        bindings = snapshot.prompt_bindings
        retrieved_section = has_retrieved_section(
            bindings.review_system_key, bindings.review_system_version
        )
        payload = None if self._context_filter is None else self._context_filter.payload
        if payload is None:
            return retrieved_section, (), (), 0
        excerpts = snapshot_excerpts(payload, retrieved_section=retrieved_section)
        return (
            retrieved_section,
            excerpts.context_blocks,
            excerpts.retrieved,
            excerpts.excluded_files,
        )

    def _check_snapshot_budget(self, context: ReviewContext) -> None:
        snapshot = context.policy_snapshot
        if snapshot is None:
            return
        if self._reflection_pass is None:
            raise RunFailure(
                "internal_error",
                "Reflection pass is required when policy snapshot is present",
            )
        if not snapshot.is_ready_for_llm:
            raise PolicyError(
                PolicyErrorCode.SNAPSHOT_INTEGRITY_ERROR,
                "Policy snapshot is not ready for LLM call",
            )
        validate_execution_profile_versions(snapshot.execution_profile)
        counter = token_counter_for(snapshot.execution_profile.counter_version)
        # The verifier route's window caps the mandatory verifier budget as well.
        verify_verifier_mandatory_budget(
            context,
            counter=counter,
            max_send_budget=self._reflection_pass.max_prompt_tokens(),
        )

    async def _draft_or_restore_review(
        self, run_id: UUID, context: ReviewContext, changed_files: tuple[ChangedFile, ...]
    ) -> tuple[ReviewContext, CallManifest | None, Mapping[str, object] | str | bytes] | None:
        saved, context = await self._restore_saved_review(run_id, context, changed_files)
        if saved is not None:
            output = VerifiedReviewOutput(saved.output, incomplete_paths=saved.incomplete_paths)
            manifest = saved.manifest or PromptBuilder().build_manifest(
                context, call_id=saved.accepted_call_id or uuid.uuid4(), stage="review"
            )
            return context, manifest, output
        try:
            reply = await self._model.draft_review(context=context)
        except (LlmCallFailed, RunFailure) as exc:
            failure = classify_failure(exc)
            if failure.error_code != LlmErrorCode.CONTEXT_OVERFLOW.value:
                raise
            # Omit exc_info: a provider 413/400 context-overflow error may quote prompt/diff text.
            _LOGGER.warning(
                "Review context overflow run_id=%s code=%s; publishing incomplete coverage",
                run_id,
                failure.error_code,
            )
            return None
        if isinstance(reply, ReviewReply):
            return reply.context, reply.manifest, reply.output
        if context.policy_snapshot is not None:
            # The legacy answer. On the snapshot path only a test fake answers so (the
            # gateway adapter always replies with ReviewReply): its fit and pre-send guards
            # did not run, and attribution checks a manifest built from the given context.
            _LOGGER.warning(
                "Snapshot-path review answered without a ReviewReply: the fit and the "
                "pre-send guards of the review adapter did not run run_id=%s",
                run_id,
            )
        return context, None, reply

    async def _restore_saved_review(
        self, run_id: UUID, context: ReviewContext, changed_files: tuple[ChangedFile, ...]
    ) -> tuple[AcceptedReviewCheckpoint | None, ReviewContext]:
        saved = (
            await self._publisher.load_accepted_output(run_id)
            if context.policy_snapshot is not None
            else None
        )
        if saved is None:
            return None, context
        try:
            ignored_paths, binary_paths = _withheld_paths(self._context_filter)
            if saved.fitted_context.get("filter_input_sha256") != _filter_input_sha256(
                changed_files, ignored_paths, binary_paths
            ):
                raise ValueError("candidate filtering input changed")
            context = _restore_fitted_context(context, saved.fitted_context)
        except (RunFailure, ValueError):
            _LOGGER.info(
                "Accepted review checkpoint cannot be reused; rerunning reviewer run_id=%s",
                run_id,
            )
            return None, context
        return saved, context

    async def _finalize_review_output(
        self,
        run_id: UUID,
        title: str,
        context: ReviewContext,
        model_output: Mapping[str, object] | str | bytes,
        *,
        changed_files: tuple[ChangedFile, ...],
        model_incomplete_paths: tuple[str, ...],
    ) -> VerifiedReviewOutput:
        verified = model_output if isinstance(model_output, VerifiedReviewOutput) else None
        incomplete_paths = tuple(
            sorted(
                set(incomplete_review_paths(changed_files, context.changed_files))
                | set(model_incomplete_paths)
                | set(verified.incomplete_paths if verified is not None else ())
            )
        )
        answer_payload = _parse_answer_payload(model_output)
        change_summary, change_summary_error = await self._summarize_change(run_id, title, context)
        return VerifiedReviewOutput(
            answer_payload,
            dropped_findings=verified.dropped_findings if verified is not None else (),
            severity_threshold=verified.severity_threshold if verified is not None else None,
            allowed_v2_rules=verified.allowed_v2_rules if verified is not None else None,
            verify_request=verified.verify_request if verified is not None else None,
            verify_response=verified.verify_response if verified is not None else None,
            incomplete_paths=incomplete_paths,
            verdicts=verified.verdicts if verified is not None else None,
            change_summary=change_summary,
            change_summary_error=change_summary_error,
        )

    async def _summarize_change(
        self, run_id: UUID, title: str, context: ReviewContext
    ) -> tuple[tuple[str, ...], str | None]:
        """The change summary agent, after every mandatory stage of a snapshot-path run (#316).

        It sees the title and the changed files the review was shown. Its failure is not the
        run's: the review is published without the text and the error code goes to
        ``review.postprocess``. Cancellation and any other error still end the attempt.
        """
        if self._change_summary is None or context.policy_snapshot is None:
            return (), None
        request = ChangeSummaryRequest(title=title, changed_files=context.changed_files)
        try:
            summary = await self._change_summary.summarize_change(request=request)
        except LlmCallFailed as exc:
            _LOGGER.warning(
                "Change summary left out run_id=%s error_code=%s", run_id, exc.error_code.value
            )
            return (), exc.error_code.value
        except PolicyError as exc:
            if exc.code is not PolicyErrorCode.SNAPSHOT_INTEGRITY_ERROR:
                raise
            # The packaged prompt misses its pin: a deploy defect, not this run's.
            _LOGGER.error("Change summary left out run_id=%s error_code=%s", run_id, exc.code.value)
            return (), exc.code.value
        return summary.sentences, None

    async def _run_reflection_pass(
        self,
        model_output: Mapping[str, object] | str | bytes,
        context: ReviewContext,
        *,
        run_id: UUID,
        reviewer_manifest: CallManifest | None = None,
        original_files: tuple[ChangedFile, ...],
    ) -> VerifiedReviewOutput:
        assert self._reflection_pass is not None
        assert context.policy_snapshot is not None
        data, raw_findings = _parse_raw_findings(model_output)
        allowed_v2_rules = _allowed_v2_rules(context.policy_snapshot)
        severity_threshold: SeverityThresholdValue = context.severity_threshold
        manifest = reviewer_manifest or PromptBuilder().build_manifest(
            context, call_id=uuid.uuid4(), stage="review"
        )
        dropped: list[DroppedCandidateRecord] = []
        candidates, cand_positions = self._validate_candidates(
            raw_findings, context, manifest, original_files, dropped
        )
        post_processor = FindingsPostProcessor.from_default_patterns()
        filtered = _filter_candidates(candidates, cand_positions, dropped, post_processor)
        incomplete = incomplete_review_paths(original_files, context.changed_files)
        if not filtered:
            await self._checkpoint_candidates(
                run_id, context, data, (), dropped, manifest.call_id, incomplete, original_files
            )
            return _empty_reflection_output(data, dropped, severity_threshold)
        plan = _ReflectionRun(
            run_id=run_id,
            context=context,
            data=data,
            manifest_call_id=manifest.call_id,
            incomplete=incomplete,
            original_files=original_files,
            allowed_v2_rules=allowed_v2_rules,
            post_processor=post_processor,
        )
        return await self._verify_and_finish_reflection(plan, filtered, cand_positions, dropped)

    async def _verify_and_finish_reflection(
        self,
        plan: _ReflectionRun,
        filtered: list[CandidateFindingItem],
        cand_positions: dict[int, int],
        dropped: list[DroppedCandidateRecord],
    ) -> VerifiedReviewOutput:
        filtered = _repair_attributions(
            filtered, cand_positions, plan.context, plan.allowed_v2_rules, plan.post_processor
        )
        await self._checkpoint_candidates(
            plan.run_id,
            plan.context,
            plan.data,
            tuple(filtered),
            dropped,
            plan.manifest_call_id,
            plan.incomplete,
            plan.original_files,
        )
        record, supported = await self._verify_candidates(
            plan.run_id,
            plan.manifest_call_id,
            plan.context,
            filtered,
            cand_positions=cand_positions,
            dropped=dropped,
        )
        return _finish_reflection(
            plan.data,
            supported=supported,
            cand_positions=cand_positions,
            severity_threshold=plan.context.severity_threshold,
            allowed_v2_rules=plan.allowed_v2_rules,
            dropped=dropped,
            record=record,
            post_processor=plan.post_processor,
        )

    def _validate_candidates(
        self,
        raw_findings: list[object],
        context: ReviewContext,
        reviewer_manifest: CallManifest,
        original_files: tuple[ChangedFile, ...],
        dropped: list[DroppedCandidateRecord],
    ) -> tuple[list[CandidateFindingItem], dict[int, int]]:
        assert context.policy_snapshot is not None
        # Names of changed files the policy stage proved ignored or binary: no text shown.
        ignored_paths, binary_paths = _withheld_paths(self._context_filter)
        candidates: list[CandidateFindingItem] = []
        cand_positions: dict[int, int] = {}
        for idx, item in enumerate(raw_findings):
            finding = _parse_candidate_finding(idx, item)
            cand_id = verifier_candidate_id(idx, finding)
            # Pass 2: Coordinates validation against fitted context (CVS §6.2 :701)
            valid_coords, coord_err = validate_v2_coordinates(
                finding,
                context.changed_files,
                original_files=original_files,
                ignored_paths=ignored_paths,
                binary_paths=binary_paths,
            )
            if not valid_coords:
                _LOGGER.info(
                    "Dropping candidate finding %s due to coordinate failure (%s)",
                    cand_id,
                    coord_err,
                )
                dropped.append(DroppedCandidateRecord(finding, coord_err or "line_absent", idx))
                continue
            # Pass 3: Validate attribution against manifest (CVS §6.2 :702, :729-730)
            valid_attr, attr_err = validate_v2_attribution(
                finding,
                reviewer_manifest,
                pr_meta=context.pr_meta,
                policy_snapshot=context.policy_snapshot,
            )
            if not valid_attr:
                _LOGGER.info(
                    "Dropping candidate finding %s due to unshown evidence (%s)", cand_id, attr_err
                )
                assert attr_err is not None
                dropped.append(DroppedCandidateRecord(finding, attr_err, idx))
                continue
            cand_positions[id(finding)] = idx
            candidates.append(CandidateFindingItem(candidate_id=cand_id, finding=finding))
        return candidates, cand_positions

    async def _verify_candidates(
        self,
        run_id: UUID,
        reviewer_call_id: UUID,
        context: ReviewContext,
        filtered: list[CandidateFindingItem],
        *,
        cand_positions: dict[int, int],
        dropped: list[DroppedCandidateRecord],
    ) -> tuple[VerificationRecord, list[CandidateFindingItem]]:
        assert self._reflection_pass is not None
        # Pass 5: Verifier invocation
        record = await self._reflection_pass.verify_recorded(
            candidates=tuple(filtered), context=context
        )
        supported, rejected = filter_verified_candidates(
            candidates=tuple(filtered),
            decisions=record.decisions,
            context=context,
            claim_syntax=self._claim_syntax,
        )
        for cand, status, _ in rejected:
            # The reason is the verifier's text and may quote the reviewed code: never logged.
            _LOGGER.info(
                "Candidate %s dropped during reflection pass (status=%s)",
                cand.candidate_id,
                status,
            )
            pos = cand_positions.get(id(cand.finding), 0)
            dropped.append(
                DroppedCandidateRecord(
                    cand.finding,
                    "contradicted" if status == "contradicted" else "insufficient_context",
                    pos,
                )
            )
        _LOGGER.info(
            "Reflection pass completed for run %s (call %s, verifier call %s): "
            "total=%d, supported=%d, rejected=%d. Decisions: %s",
            run_id,
            reviewer_call_id,
            record.accepted_call_id,
            len(filtered),
            len(supported),
            len(rejected),
            [(d.candidate_id, d.status) for d in record.decisions],
        )
        return record, supported

    async def _checkpoint_candidates(
        self,
        run_id: UUID,
        context: ReviewContext,
        output: dict[str, object],
        candidates: tuple[CandidateFindingItem, ...],
        dropped: list[DroppedCandidateRecord],
        accepted_call_id: UUID,
        incomplete_paths: tuple[str, ...],
        original_files: tuple[ChangedFile, ...],
    ) -> None:
        ignored_paths, binary_paths = _withheld_paths(self._context_filter)
        saved = await self._publisher.checkpoint_candidates(
            run_id,
            output,
            tuple(candidate.candidate_id for candidate in candidates),
            candidates=[candidate.finding.model_dump(mode="json") for candidate in candidates],
            dropped=[
                {
                    "finding": (
                        dict(item.finding)
                        if isinstance(item.finding, Mapping)
                        else item.finding.model_dump(mode="json")
                    ),
                    "drop_reason": item.drop_reason,
                    "position": item.position,
                }
                for item in dropped
            ],
            accepted_call_id=accepted_call_id,
            incomplete_paths=incomplete_paths,
            fitted_context=_fitted_context_checkpoint(
                context,
                original_files,
                ignored_paths,
                binary_paths,
            ),
        )
        if not saved:
            raise _CheckpointRejected


def _finding_verdicts(
    record: VerificationRecord,
    supported: Sequence[CandidateFindingItem],
    final_findings: Sequence[ReviewFinding | ReviewFindingV2],
) -> dict[int, FindingVerdict]:
    """The verifier's decision on each final finding, by the index of the finding."""
    decisions = {decision.candidate_id: decision for decision in record.decisions}
    # CONTRACT: the passes after the verifier keep the candidate's finding object.
    verdicts = {
        id(cand.finding): FindingVerdict(
            decision.status,
            tuple(decision.requirement_refs),
            record.rule_line_refs.get(cand.candidate_id),
        )
        for cand in supported
        if (decision := decisions.get(cand.candidate_id)) is not None
    }
    return {
        index: verdicts[id(finding)]
        for index, finding in enumerate(final_findings)
        if id(finding) in verdicts
    }


def _prompt_sha256(context: ReviewContext) -> str:
    prompt = PromptBuilder().build_prompt(context)
    payload = json.dumps([prompt.system, prompt.user], ensure_ascii=False, separators=(",", ":"))
    return sha256(payload.encode("utf-8")).hexdigest()


def _withheld_paths(
    context_filter: ReviewContextFilter | None,
) -> tuple[frozenset[str], frozenset[str]]:
    if context_filter is None:
        return frozenset(), frozenset()
    return context_filter.ignored_file_paths, context_filter.binary_file_paths


def _filter_input_sha256(
    original_files: tuple[ChangedFile, ...],
    ignored_paths: frozenset[str],
    binary_paths: frozenset[str] = frozenset(),
) -> str:
    payload: dict[str, object] = {
        "files": [asdict(file) for file in original_files],
        "ignored": sorted(ignored_paths),
    }
    if binary_paths:
        # Omit the key when empty so existing checkpoints keep identical hashes on deploy.
        payload["binary"] = sorted(binary_paths)
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest()


def _fitted_context_checkpoint(
    context: ReviewContext,
    original_files: tuple[ChangedFile, ...],
    ignored_paths: frozenset[str],
    binary_paths: frozenset[str] = frozenset(),
) -> dict[str, object]:
    return {
        "pr_meta": _PR_META_ADAPTER.dump_python(context.pr_meta, mode="json"),
        "filter_input_sha256": _filter_input_sha256(original_files, ignored_paths, binary_paths),
        "changed_files": [
            {
                "path": file.path,
                "status": file.status,
                "lines": [[line.number, line.type, line.content] for line in file.lines],
                "total_lines": file.total_lines,
            }
            for file in context.changed_files
        ],
        "omitted_files": list(context.omitted_files),
        "context_block_ids": [block.block_id for block in context.context_blocks],
        "retrieved_ids": [block.block_id for block in context.retrieved],
        "prompt_sha256": _prompt_sha256(context),
    }


def _restore_fitted_context(context: ReviewContext, checkpoint: dict[str, object]) -> ReviewContext:
    try:
        pr_meta = _PR_META_ADAPTER.validate_python(checkpoint["pr_meta"])
        raw_files = checkpoint["changed_files"]
        omitted = checkpoint["omitted_files"]
        context_ids = checkpoint["context_block_ids"]
        retrieved_ids = checkpoint["retrieved_ids"]
        expected_digest = checkpoint["prompt_sha256"]
        if not (
            isinstance(raw_files, list)
            and isinstance(omitted, list)
            and all(isinstance(path, str) for path in omitted)
            and isinstance(context_ids, list)
            and isinstance(retrieved_ids, list)
            and isinstance(expected_digest, str)
        ):
            raise ValueError("invalid fitted context shape")
        files = []
        for value in raw_files:
            if not isinstance(value, dict) or not isinstance(value.get("lines"), list):
                raise ValueError("invalid fitted file")
            lines = tuple(
                DiffLine(number, cast(LineType, kind), content)
                for number, kind, content in value["lines"]
            )
            files.append(
                ChangedFile(
                    path=value["path"],
                    status=cast(FileStatus, value["status"]),
                    lines=lines,
                    total_lines=value["total_lines"],
                )
            )
        available_context = {block.block_id: block for block in context.context_blocks}
        available_retrieved = {block.block_id: block for block in context.retrieved}
        fitted = replace(
            context,
            pr_meta=pr_meta,
            changed_files=tuple(files),
            omitted_files=tuple(omitted),
            context_blocks=tuple(available_context[block_id] for block_id in context_ids),
            retrieved=tuple(available_retrieved[block_id] for block_id in retrieved_ids),
        )
        if _prompt_sha256(fitted) != expected_digest:
            raise ValueError("fitted prompt changed")
        return fitted
    except (KeyError, TypeError, ValueError) as exc:
        raise RunFailure(
            "internal_error", "Accepted review fitted context cannot be restored"
        ) from exc


def _parse_raw_findings(
    model_output: Mapping[str, object] | str | bytes,
) -> tuple[dict[str, object], list[object]]:
    if isinstance(model_output, (str, bytes)):
        try:
            data = json.loads(model_output)
        except json.JSONDecodeError as exc:
            raise InvalidReviewOutput(f"Malformed review model JSON output: {exc}") from exc
    elif isinstance(model_output, Mapping):
        data = dict(model_output)
    else:
        raise InvalidReviewOutput(f"Unexpected review model output type: {type(model_output)}")
    if not isinstance(data, dict):
        raise InvalidReviewOutput(f"Expected dict for review model output, got {type(data)}")
    raw_findings = data.get("findings")
    if raw_findings is None or not isinstance(raw_findings, list):
        raise InvalidReviewOutput("Review model output missing 'findings' list")
    if len(raw_findings) > 10:
        raise InvalidReviewOutput("Draft review exceeded maximum of 10 findings")
    return data, raw_findings


def _allowed_v2_rules(snapshot: PolicySnapshot) -> frozenset[str]:
    allowed: set[str] = set()
    if snapshot.rules.is_present:
        allowed.add(".review/rules.md")
    if snapshot.agents.is_present:
        allowed.add("AGENTS.md")
    return frozenset(allowed)


def _parse_candidate_finding(idx: int, item: object) -> ReviewFindingV2:
    try:
        if isinstance(item, ReviewFindingV2):
            return item
        if isinstance(item, dict):
            payload = item
        elif hasattr(item, "model_dump"):
            payload = item.model_dump()
        else:
            raise InvalidReviewOutput(f"Unsupported finding type in draft review: {type(item)}")
        if "evidence_refs" not in payload:
            raise InvalidReviewOutput(
                f"Candidate finding at index {idx} missing required evidence_refs"
            )
        return ReviewFindingV2.model_validate(payload)
    except InvalidReviewOutput:
        raise
    except ValidationError as err:
        sanitized = "; ".join(
            f"{'.'.join(str(loc) for loc in e['loc'])}: {e['msg']}" for e in err.errors()
        )
        msg = f"Malformed candidate finding at index {idx}: {sanitized}"
        raise InvalidReviewOutput(msg) from err
    except ValueError as err:
        raise InvalidReviewOutput(
            f"Malformed candidate finding at index {idx}: {str(err)[:200]}"
        ) from err


def _filter_candidates(
    candidates: list[CandidateFindingItem],
    cand_positions: dict[int, int],
    dropped: list[DroppedCandidateRecord],
    post_processor: FindingsPostProcessor,
) -> list[CandidateFindingItem]:
    # Pass 4: Coordinates, lint filter, and dedup BEFORE verifier (CVS §6.2 :704)
    processed = [
        ProcessedFinding(c.finding, cand_positions.get(id(c.finding), idx), "inline")
        for idx, c in enumerate(candidates)
    ]
    kept, lint_dropped = post_processor.drop_lint_patterns(processed)
    dropped.extend(
        DroppedCandidateRecord(item.finding, "lint_pattern", item.position) for item in lint_dropped
    )
    kept, dup_dropped = post_processor.deduplicate(kept)
    dropped.extend(
        DroppedCandidateRecord(item.finding, "duplicate", item.position) for item in dup_dropped
    )
    kept_ids = {id(p.finding) for p in kept}
    return [c for c in candidates if id(c.finding) in kept_ids]


def _repair_attributions(
    filtered: list[CandidateFindingItem],
    cand_positions: dict[int, int],
    context: ReviewContext,
    allowed_v2_rules: frozenset[str],
    post_processor: FindingsPostProcessor,
) -> list[CandidateFindingItem]:
    # #247 p3 (RULES §8.2): remove wrong attribution before the verifier sees the candidate.
    rule_names = frozenset(rule.name for rule in context.rules)
    repaired_candidates: list[CandidateFindingItem] = []
    for cand in filtered:
        position = cand_positions.get(id(cand.finding), 0)
        repaired = post_processor.repair_attribution(
            ProcessedFinding(cand.finding, position, "inline"),
            rule_names,
            allowed_v2_rules=allowed_v2_rules,
        ).finding
        # CONTRACT: the repair copies the finding it gets (model_copy keeps ReviewFindingV2).
        assert isinstance(repaired, ReviewFindingV2)
        # CONTRACT: positions are keyed by id(); a repaired copy is a new object.
        cand_positions[id(repaired)] = position
        repaired_candidates.append(CandidateFindingItem(cand.candidate_id, repaired))
    return repaired_candidates


def _apply_severity_threshold(
    supported: list[CandidateFindingItem],
    cand_positions: dict[int, int],
    severity_threshold: SeverityThresholdValue,
    dropped: list[DroppedCandidateRecord],
    post_processor: FindingsPostProcessor,
) -> tuple[list[ReviewFindingV2], int]:
    # Pass 6: Severity threshold after verifier (CVS §6.2 :705)
    processed = [
        ProcessedFinding(cand.finding, cand_positions.get(id(cand.finding), idx), "inline")
        for idx, cand in enumerate(supported)
    ]
    surviving, below_threshold = post_processor.drop_below_threshold(processed, severity_threshold)
    dropped.extend(
        DroppedCandidateRecord(item.finding, "severity_threshold", item.position)
        for item in below_threshold
    )
    return [cast(ReviewFindingV2, p.finding) for p in surviving], len(below_threshold)


def _parse_answer_payload(
    model_output: Mapping[str, object] | str | bytes,
) -> dict[str, object]:
    try:
        answer_payload = (
            dict(model_output) if isinstance(model_output, Mapping) else json.loads(model_output)
        )
    except (ValueError, TypeError) as exc:
        raise InvalidReviewOutput("Malformed review model JSON output") from exc
    if not isinstance(answer_payload, dict):
        raise InvalidReviewOutput("Review model output must be an object")
    return answer_payload


def _empty_reflection_output(
    data: dict[str, object],
    dropped: list[DroppedCandidateRecord],
    severity_threshold: SeverityThresholdValue,
) -> VerifiedReviewOutput:
    data["findings"] = []
    data["summary"] = build_deterministic_summary(())
    return VerifiedReviewOutput(
        data,
        dropped_findings=tuple(dropped),
        severity_threshold=severity_threshold,
        # R12: no verifier call happened, so publication keeps its own attribution check.
        allowed_v2_rules=None,
    )


@dataclass(frozen=True)
class _ReflectionRun:
    run_id: UUID
    context: ReviewContext
    data: dict[str, object]
    manifest_call_id: UUID
    incomplete: tuple[str, ...]
    original_files: tuple[ChangedFile, ...]
    allowed_v2_rules: frozenset[str]
    post_processor: FindingsPostProcessor


def _finish_reflection(
    data: dict[str, object],
    *,
    supported: list[CandidateFindingItem],
    cand_positions: dict[int, int],
    severity_threshold: SeverityThresholdValue,
    allowed_v2_rules: frozenset[str],
    dropped: list[DroppedCandidateRecord],
    record: VerificationRecord,
    post_processor: FindingsPostProcessor,
) -> VerifiedReviewOutput:
    final_findings, below_count = _apply_severity_threshold(
        supported, cand_positions, severity_threshold, dropped, post_processor
    )
    data["findings"] = [f.model_dump() for f in final_findings]
    # Deterministic summary is ALWAYS built from post-threshold supported findings (CVS §8.2)
    data["summary"] = build_deterministic_summary(final_findings, below_threshold_count=below_count)
    return _verified_output(
        data,
        dropped=dropped,
        severity_threshold=severity_threshold,
        allowed_v2_rules=allowed_v2_rules,
        record=record,
        supported=supported,
        final_findings=final_findings,
    )


def _verified_output(
    data: dict[str, object],
    *,
    dropped: list[DroppedCandidateRecord],
    severity_threshold: SeverityThresholdValue,
    allowed_v2_rules: frozenset[str],
    record: VerificationRecord,
    supported: list[CandidateFindingItem],
    final_findings: list[ReviewFindingV2],
) -> VerifiedReviewOutput:
    return VerifiedReviewOutput(
        data,
        dropped_findings=tuple(dropped),
        severity_threshold=severity_threshold,
        allowed_v2_rules=allowed_v2_rules,
        # llm.verify (PIPELINE_SPEC:177): manifest_id is the stored manifest of the
        # accepted verifier call, null without a manifest store; reason is never stored.
        verify_request={
            "candidate_ids": list(record.candidate_ids),
            "accepted_call_id": (
                None if record.accepted_call_id is None else str(record.accepted_call_id)
            ),
            "manifest_id": None if record.manifest_id is None else str(record.manifest_id),
        },
        verify_response={
            "decisions": [
                decision.model_dump(mode="json", exclude={"reason"})
                for decision in record.decisions
            ]
        },
        verdicts=_finding_verdicts(record, supported, final_findings),
    )
