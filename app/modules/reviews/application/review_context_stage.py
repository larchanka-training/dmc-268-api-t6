"""Run the policy and context steps of a review run.

The stage runs after the diff of the attempt is stored and before any model call. It
enforces the policy: an invalid or unreadable policy fails the run with its code, a
change whose every file is ignored is skipped, and ignored files are withheld from the
prompt of the review. The assembled context itself is recorded in the run trace;
feeding it to the model belongs to the integration with the LLM pipeline (§12).
"""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from hashlib import sha256
from types import MappingProxyType
from typing import Any
from uuid import UUID

from app.modules.code_index.domain.enums import RagIndexStatus
from app.modules.code_index.domain.rag_index import RagIndex
from app.modules.reviews.application.check_runs import RunProviderCheckpoint
from app.modules.reviews.application.conventions import conventions_cache_key
from app.modules.reviews.application.diff_map import (
    DiffMap,
    DiffOmissionReason,
    VcsProviderName,
    build_diff_map,
    diagnostic_text,
    has_reviewable_hunks,
    is_supported_path,
)
from app.modules.reviews.application.file_omissions import (
    FileOmission,
    FileOmissionReason,
    RunDiffClassification,
    classify_run_diff,
)
from app.modules.reviews.application.get_run_diff import DiffSnapshot, over_max_diff_lines
from app.modules.reviews.application.policy_errors import PolicyError, PolicyErrorCode
from app.modules.reviews.application.policy_snapshot import PolicySnapshot, PromptBindings
from app.modules.reviews.application.prepare_policy_snapshot import PreparePolicySnapshot
from app.modules.reviews.application.process_run import RunVcsInput, RunVcsRepository
from app.modules.reviews.application.prompt_budget import (
    PolicyBudgetExceededError,
    token_counter_for,
    validate_execution_profile_versions,
    verify_policy_budget,
)
from app.modules.reviews.application.rag_index import (
    OpenReviewIndex,
    RagReadiness,
    has_retrieved_section,
    hides_retrieved_comments,
    hides_retrieved_strings,
)
from app.modules.reviews.application.review_context import (
    BuildReviewContext,
    ContextBlock,
    ContextStatus,
    NoReviewableText,
    RagPlan,
    RagStats,
    RetrievedBlock,
    ReviewContextPayload,
    SummaryOnlyReview,
)
from app.modules.reviews.application.review_ignore import (
    IgnoreMatcher,
    IgnoreResult,
    apply_ignore,
    resolve_unknown_line_counts,
    snapshot_ignore_policy,
)
from app.modules.reviews.application.review_path import ReviewBinding, snapshot_for_review
from app.modules.reviews.application.run_coverage import (
    RunCoverage,
    coverage_published_for_summary_only,
    project_run_coverage,
    snapshot_vcs_file,
)
from app.modules.reviews.application.run_failures import (
    RequiredSourceUnavailable,
    RunCancelled,
    RunFailure,
    RunSkipped,
)
from app.modules.reviews.application.run_trace import (
    ContextPayloadStore,
    RunTrace,
    traced_step,
)
from app.modules.reviews.application.vcs_diff import (
    MergeBaseProvider,
    MergeBaseUnavailable,
    VcsFile,
    VcsProvider,
)

_LOGGER = logging.getLogger(__name__)
FAST_CONTEXT_TOKEN_BUDGET = 60_000
# A legacy run still sends these inventories to the model (#130). They are not the
# residual no_reviewable_files stop.
_LEGACY_MODEL_OMISSIONS = frozenset(
    {DiffOmissionReason.UNSUPPORTED_PATH, DiffOmissionReason.IDENTITY_UNRESOLVED}
)
_MAX_TRACED_BLOCKS = 200
# ``context.rag`` of a build that had a RAG plan and failed: the slot did not complete.
_RAG_BUILD_FAILED = "context_build_failed"
# Coverage exclusions whose text is withheld by policy (a mask, a built-in exclusion or the
# generated marker): an anchor on such a file is ``ignored_file`` (CVS §6.2 pass 2). A
# binary or empty file is excluded too, yet an anchor on it is not proven ignored.
_IGNORED_FILE_REASONS = frozenset({FileOmissionReason.IGNORED_FILE, FileOmissionReason.GENERATED})
_BINARY_FILE_REASONS = frozenset({FileOmissionReason.BINARY})


def _service_excluded_names(
    stored: list[DiffSnapshot],
    diff_map: DiffMap,
    classification: RunDiffClassification,
    *,
    reasons: frozenset[FileOmissionReason] | None = None,
) -> frozenset[str]:
    """Names of stored files excluded in ``file_omissions``, as the deny-set holds them.

    ``reasons`` keeps only the exclusions with one of these ``file_omissions`` reasons.
    The source of a copy stays its own file: only the copy is withheld.
    """
    names: set[str] = set()
    for snapshot, file in zip(stored, diff_map.files, strict=True):
        omission = classification.file_omissions.get(file.file_id)
        if omission is None or omission.classification != "excluded":
            continue
        if reasons is not None and omission.reason not in reasons:
            continue
        names.add(snapshot.filename)
        if snapshot.previous_filename is not None and snapshot.status != "copied":
            names.add(snapshot.previous_filename)
    return frozenset(name for name in names if is_supported_path(name))


def vcs_file_from_snapshot(snapshot: DiffSnapshot) -> VcsFile:
    """Shared durable-snapshot conversion for context and publication DiffMap."""
    return snapshot_vcs_file(snapshot)


def policy_summary(snapshot: PolicySnapshot) -> dict[str, Any]:
    """What was loaded, without any document content."""
    return {
        "policy_snapshot_id": str(snapshot.snapshot_id),
        "policy_base_sha": snapshot.policy_base_sha,
        "policy_digest": snapshot.policy_digest,
        "documents": [
            {
                "path": document.path,
                "presence": document.presence.value,
                "bytes": document.byte_count,
                "lines": document.line_count,
            }
            for document in (snapshot.rules, snapshot.agents)
        ],
        "ignore_patterns": len(snapshot.ignore_patterns),
        "ignore_digest": snapshot.ignore_digest,
    }


def _diff_pins(diff_map: DiffMap) -> dict[str, Any]:
    """Inventory pin fields recorded in ``context.build`` responses."""
    pins: dict[str, Any] = {
        "diff_old_sha": diff_map.diff_old_sha,
        "file_list_complete": diff_map.file_list_complete,
    }
    if diff_map.incomplete_reasons:
        pins["incomplete_reasons"] = [reason.value for reason in diff_map.incomplete_reasons]
    return pins


def _with_live_base(diff: dict[str, Any], pr_base_sha: str | None) -> dict[str, Any]:
    """The traced ``diff`` with the live base of a PR that left its pinned base.

    A PR on its pinned base records no key. The live base is recorded in the trace only,
    never in the diff map or its digest.
    """
    if pr_base_sha is None:
        return diff
    return diff | {"pr_base_sha": pr_base_sha}


def context_summary(
    diff_map: DiffMap, payload: ReviewContextPayload, *, pr_base_sha: str | None = None
) -> dict[str, Any]:
    """Counts and source ranges of the context; the text of a block is never stored here.

    ``pr_base_sha`` is the live base of a PR that left its pinned base; it is recorded
    here only, never in the diff map or its digest.
    """
    # Retrieved blocks of the RAG slot count with the blocks of the diff files.
    counted: tuple[ContextBlock | RetrievedBlock, ...] = (*payload.blocks, *payload.retrieved)
    tokens: Counter[str] = Counter()
    tokens_by_role: Counter[str] = Counter()
    for block in counted:
        tokens[block.level.value] += block.tokens
        tokens_by_role[block.source.role.value] += block.tokens
    raw_diff: dict[str, Any] = {
        "digest": diff_map.digest,
        "files": len(diff_map.files),
        **_diff_pins(diff_map),
    }
    diff = _with_live_base(raw_diff, pr_base_sha)
    return {
        "status": payload.status.value,
        "reason": payload.reason,
        **(
            {"degraded_error_codes": list(payload.degraded_error_codes)}
            if payload.degraded_error_codes
            else {}
        ),
        "diff": diff,
        "reviewable_lines": payload.reviewable_lines,
        "ignored_files": payload.ignored_files,
        "levels_present": [level.value for level in payload.levels_present],
        "blocks_by_level": dict(Counter(block.level.value for block in counted)),
        "tokens_by_level": dict(tokens),
        "tokens_by_role": dict(tokens_by_role),
        "tokens_used": payload.tokens_used,
        "imports": dict(Counter(ref.resolution.value for ref in payload.imports)),
        "omissions": [
            {
                "reason": item.reason,
                "path": item.path,
                "count": item.count,
                "diagnostic_path": None
                if item.diagnostic_path is None
                else diagnostic_text(item.diagnostic_path),
            }
            for item in payload.omissions
        ],
        "blocks": [
            {
                "level": block.level.value,
                "role": block.source.role.value,
                "path": block.source.path,
                "side": None if block.source.side is None else block.source.side.value,
                "ranges": [[item.start_line, item.end_line] for item in block.source.ranges],
                "related": [
                    {
                        "side": None if ref.side is None else ref.side.value,
                        "path": ref.path,
                        "revision": ref.revision,
                        "ranges": [[item.start_line, item.end_line] for item in ref.ranges],
                    }
                    for ref in block.related_sources
                ],
                "representation": block.representation.value,
                "tokens": block.tokens,
                "truncated": block.truncated,
                "reason": block.source.reason,
            }
            for block in payload.blocks[:_MAX_TRACED_BLOCKS]
        ]
        # Retrieved blocks, bounded by their slot, each with the revision of its side.
        + [_traced_retrieved(block) for block in payload.retrieved],
    }


def _traced_retrieved(block: RetrievedBlock) -> dict[str, Any]:
    source = block.source
    return {
        "level": block.level.value,
        "role": source.role.value,
        "path": source.path,
        "side": None if source.side is None else source.side.value,
        "revision": source.revision,
        "ranges": [[item.start_line, item.end_line] for item in source.ranges],
        "representation": block.representation.value,
        "tokens": block.tokens,
        "reason": source.reason,
    }


@dataclass(frozen=True)
class _RagStep:
    """What the RAG gate found, kept until ``context.build`` is recorded: the gate runs
    before the build, its step follows the build's in the trace.

    With a ``plan`` the build fills the RAG slot and its stats give the response;
    ``response`` is then what a caught build failure records: the gate let RAG in, the
    slot did not complete, nothing is counted.
    """

    request: dict[str, Any]
    response: dict[str, Any]
    started_at: datetime
    duration_ms: int
    plan: RagPlan | None = None


def _not_ready(index: RagIndex) -> dict[str, Any] | None:
    """The ``not_ready`` response of an index that cannot serve the review; None when it
    can or RAG is off. ``disabled`` is never a reason (AC6)."""
    reason = index.not_ready_reason
    if reason is None:
        return None
    response: dict[str, Any] = {"outcome": "not_ready", "reason": reason.value}
    if reason is RagIndexStatus.FAILED:
        response["error_code"] = index.last_error_code
    return response


def _rag_readiness(
    readiness: RagReadiness, prompt: PromptBindings
) -> tuple[dict[str, Any], dict[str, Any], RagPlan | None] | None:
    """Request, response and plan of ``context.rag``; None when RAG is not in effect.

    Readiness is read only through ``RagIndex`` (AC6). A usable index gets a plan only
    when the pinned review prompt shows retrieved blocks (M6).
    """
    index = readiness.index
    if not readiness.enabled or index is None:
        return None
    response: dict[str, Any] | None
    plan: RagPlan | None = None
    if not index.usable:
        response = _not_ready(index)
        if response is None:
            return None
    elif index.indexed_commit_sha is not None and has_retrieved_section(
        prompt.review_system_key, prompt.review_system_version
    ):
        plan = RagPlan(
            hide_comments=hides_retrieved_comments(
                prompt.review_system_key, prompt.review_system_version
            ),
            hide_strings=hides_retrieved_strings(
                prompt.review_system_key, prompt.review_system_version
            ),
        )
        response = {"outcome": "used", "reason": _RAG_BUILD_FAILED}
    else:
        response = {"outcome": "not_ready", "reason": "prompt_version"}
    request = {
        "index_status": index.status.value,
        "indexed_commit_sha": index.indexed_commit_sha,
        "default_head_sha": readiness.default_head_sha,
        "stale": index.status is RagIndexStatus.STALE,
    }
    return request, response, plan


def _rag_used(stats: RagStats) -> dict[str, Any]:
    """The response of a build that had a RAG plan: counters only, no path.

    A failed slot gives its error. An index the graph read found no longer usable gives
    its fresh status, not ``used`` with nothing found; an index turned off after the gate
    reads as empty there. A return before the slot keeps its reason and zero counters (M8).
    """
    if stats.error_type is not None:
        return {"error": {"type": stats.error_type, "message": stats.error_message}}
    if stats.index is not None and not stats.index.usable:
        return _not_ready(stats.index) or {
            "outcome": "not_ready",
            "reason": RagIndexStatus.EMPTY.value,
        }
    response: dict[str, Any] = {"outcome": "used"}
    if stats.reason is not None:
        response["reason"] = stats.reason
    response["candidates"] = {
        "found": stats.found,
        "confirmed": stats.confirmed,
        "dropped": dict(stats.dropped),
    }
    response["tokens"] = stats.tokens
    return response


def _verify_policy_budget(snapshot: PolicySnapshot) -> None:
    """Fail closed when the rendered policy documents exceed the pinned profile's budget."""
    profile = snapshot.execution_profile
    try:
        verify_policy_budget(
            snapshot,
            token_counter_for(profile.counter_version),
            max_policy_tokens=profile.max_policy_tokens,
        )
    except PolicyBudgetExceededError as exc:
        raise PolicyError(
            PolicyErrorCode.PROMPT_BUDGET_EXCEEDED,
            "The rendered policy documents exceed the token budget of the pinned profile",
            limit=exc.limit,
            actual=exc.actual,
        ) from exc


class ReviewContextStage:
    """Policy snapshot, diff map, ignore and context of one run, recorded in its trace."""

    def __init__(
        self,
        *,
        runs: RunVcsRepository,
        checkpoint: RunProviderCheckpoint,
        vcs: VcsProvider,
        merge_base: MergeBaseProvider,
        prepare_policy: PreparePolicySnapshot,
        context_builder: Callable[[RunVcsInput], BuildReviewContext],
        context_budget: Callable[[], AbstractContextManager[None]] | None = None,
        trace: RunTrace | None = None,
        token_budget: int = FAST_CONTEXT_TOKEN_BUDGET,
        builtin_excluded: Callable[[str], bool] = lambda path: False,
        rag: OpenReviewIndex | None = None,
        payloads: ContextPayloadStore | None = None,
    ) -> None:
        self._runs = runs
        self._checkpoint = checkpoint
        self._vcs = vcs
        self._merge_base = merge_base
        self._prepare_policy = prepare_policy
        self._context_builder = context_builder
        self._context_budget = context_budget
        self._trace = trace
        self._token_budget = token_budget
        # Built-in exclusions of the service (generated files): part of the effective
        # exclusion next to the masks of the repository.
        self._builtin_excluded = builtin_excluded
        # None: no index access and no ``context.rag`` step (eval, replay).
        self._rag = rag
        # The run's ``context_payloads`` row; None: the build is only traced (tests, eval).
        self._payloads = payloads
        self._denied_paths: frozenset[str] = frozenset()
        self._ignored_file_paths: frozenset[str] = frozenset()
        self._binary_file_paths: frozenset[str] = frozenset()
        self._file_omissions: Mapping[str, FileOmission] = MappingProxyType({})
        self._snapshot: PolicySnapshot | None = None
        # The snapshot the review is given; None on the legacy path.
        self._snapshot_for_llm: PolicySnapshot | None = None
        # The context built for this attempt; None before the build or after a failed one.
        self._payload: ReviewContextPayload | None = None
        self._matcher: IgnoreMatcher | None = None
        self._diff_old_sha: str | None = None
        self._head_sha: str | None = None
        # The live PR base of the attempt when it differs from the pinned one, else None.
        self._pr_base_sha: str | None = None

    @property
    def snapshot_for_llm(self) -> PolicySnapshot | None:
        """The attempt's snapshot when the run takes the snapshot path, else ``None``."""
        return self._snapshot_for_llm

    @property
    def payload(self) -> ReviewContextPayload | None:
        """The context the attempt's build produced; ``None`` when it failed or did not run."""
        return self._payload

    @property
    def ignored_file_paths(self) -> frozenset[str]:
        """Names of changed files of proven identity whose text the policy withholds.

        A mask, a built-in exclusion or the generated marker excluded them; a binary or
        empty file is withheld as well but is not among them.
        """
        return self._ignored_file_paths

    @property
    def binary_file_paths(self) -> frozenset[str]:
        """Names of proven binary changed files that policy masks did not ignore."""
        return self._binary_file_paths

    @property
    def file_omissions(self) -> Mapping[str, FileOmission]:
        """Immutable run-owned ``file_omissions[file_id]`` classification (#236)."""
        return self._file_omissions

    @property
    def diff_old_sha(self) -> str | None:
        """The old-side diff revision (merge base) established for the current attempt."""
        return self._diff_old_sha

    @property
    def head_sha(self) -> str | None:
        """The head revision of the attempt's diff map: its stored diff and excerpts."""
        return self._head_sha

    @property
    def policy_key(self) -> str | None:
        """The key of the conventions cache entry this attempt may reuse.

        On the legacy path it is the attempt's ignore key: the masks and built-in
        exclusions are in ``ignore_digest``, and a rename or copy also withholds names no
        mask matches, so an entry made while such a file was still allowed is not reused
        once it is tainted. On the snapshot path it is the ``repo-conventions-v2`` digest
        over that ignore key, the policy documents, the service defaults, the pinned
        conventions prompt and the counter (R5, TL-7), so no entry of a legacy run is reused.
        """
        ignore_key = self._ignore_key()
        if self._snapshot_for_llm is not None:
            return conventions_cache_key(self._snapshot_for_llm, ignore_key)
        return ignore_key

    def _ignore_key(self) -> str | None:
        if self._snapshot is None or self._matcher is None:
            return None
        tainted = sorted(
            path
            for path in self._denied_paths
            if is_supported_path(path)
            and not self._builtin_excluded(path)
            and self._matcher.match(path) is None
        )
        if not tainted:
            return self._snapshot.ignore_digest
        payload = json.dumps([self._snapshot.ignore_digest, tainted], separators=(",", ":"))
        return sha256(payload.encode("utf-8")).hexdigest()

    def excluded(self, path: str) -> bool:
        """Whether the policy of this attempt withholds the path from every model input.

        The effective exclusion: a path outside the path contract, any name of an
        ignored changed file, a built-in exclusion of the service, and every repository
        path that matches a mask of the policy.
        """
        if not is_supported_path(path) or path in self._denied_paths:
            return True
        if self._builtin_excluded(path):
            return True
        return self._matcher is not None and self._matcher.match(path) is not None

    def excludes_change(self, path: str, previous_path: str | None) -> bool:
        """Whether a changed file is withheld; a rename or copy is checked by both names."""
        return any(self.excluded(item) for item in (path, previous_path) if item)

    async def begin(self, run_id: UUID) -> None:
        """Establish the policy of the attempt before its diff is stored or counted."""
        await self._checkpoint()
        run = await self._runs.get_run_vcs_input(run_id)
        if run is None:
            raise RunCancelled("installation_unavailable")
        request = {"policy_base_sha": run.base_sha}
        async with traced_step(self._trace, run_id, "policy.load", request) as step:
            try:
                self._snapshot = await self._prepare_policy.execute(run_id)
                validate_execution_profile_versions(self._snapshot.execution_profile)
                # The pinned review prompt picks the path. A snapshot-path run that cannot be
                # served fails here, before the conventions call.
                # CONTRACT: the snapshot's prompt bindings are the run's pins (checked on every
                # read of a stored snapshot), so they name the review prompt the run pinned.
                bindings = self._snapshot.prompt_bindings
                snapshot_for_llm = snapshot_for_review(
                    ReviewBinding(
                        bindings.review_system_id,
                        bindings.review_system_key,
                        bindings.review_system_version,
                        run.provider,
                    ),
                    self._snapshot,
                )
                if snapshot_for_llm is not None:
                    # R7 (TL-8): policy documents over their budget end the attempt here,
                    # before the conventions and the review model; legacy runs are not checked.
                    _verify_policy_budget(snapshot_for_llm)
                self._snapshot_for_llm = snapshot_for_llm
            except PolicyError as exc:
                # RFS §9: every policy failure of the run names its pinned base, also the
                # checks that do not know it: the profile, the stored documents, the
                # refusals of the review path selector and the policy budget.
                if exc.policy_base_sha is None:
                    exc.policy_base_sha = run.base_sha
                raise
            step.response = policy_summary(self._snapshot)
            # The snapshot keeps validated masks; the matcher is rebuilt from them, with their
            # source lines when its rules text still gives them back.
            self._matcher = IgnoreMatcher(
                snapshot_ignore_policy(self._snapshot),
                policy_base_sha=self._snapshot.policy_base_sha,
            )

    async def run(self, run_id: UUID) -> ReviewContextPayload | None:
        """Enforce the policy of the run, then build its context.

        The policy part is mandatory: the snapshot, the diff of the attempt and the
        ignore decisions. If it cannot be established the attempt fails, and a change
        whose every file is ignored is skipped, both before any model call. Only then
        comes the optional enrichment: its failure is logged, the exclusions stay in
        force and the review continues with the diff.
        """
        self._denied_paths = frozenset()
        self._ignored_file_paths = frozenset()
        self._binary_file_paths = frozenset()
        self._file_omissions = MappingProxyType({})
        self._diff_old_sha = None
        self._head_sha = None
        self._pr_base_sha = None
        self._payload = None
        if self._snapshot is None or self._matcher is None:
            await self.begin(run_id)
        snapshot, matcher = self._snapshot, self._matcher
        assert snapshot is not None and matcher is not None
        await self._checkpoint()
        run = await self._runs.get_run_vcs_input(run_id)
        stored = await self._runs.get_run_snapshots(run_id) if run is not None else None
        if run is None:
            raise RunCancelled("installation_unavailable")
        if stored is None:
            raise LookupError(f"run {run_id} has no stored diff")

        pull_request = await self._vcs.get_pull_request(run.locator, checkpoint=self._checkpoint)
        if pull_request.head_sha != run.head_sha:
            raise RunFailure("diff_fetch_failed", "pull request head changed after the diff")
        if pull_request.base_sha != run.base_sha:
            # A retarget after the diff was stored: the stored patches, the merge base and
            # the policy all stay on the pinned base; the live one is only recorded.
            _LOGGER.warning(
                "Pull request base differs from the pinned run base "
                "run_id=%s pinned_base_sha=%s pr_base_sha=%s",
                run_id,
                run.base_sha,
                pull_request.base_sha,
            )
            self._pr_base_sha = pull_request.base_sha
            pull_request = replace(pull_request, base_sha=run.base_sha)
        if not stored and pull_request.meta.files_changed == 0:
            # The file list and the counter of the provider agree: nothing was changed.
            await self._record_nothing_to_review(
                run_id, snapshot, run.head_sha, ContextStatus.NO_CHANGES, digest=None, files=0
            )
            raise RunSkipped("no_changes")
        try:
            diff_old_sha: str | None = await self._merge_base.get_merge_base(
                pull_request, checkpoint=self._checkpoint
            )
        except MergeBaseUnavailable:
            # The old side stays unknown; it is never replaced by the policy base.
            _LOGGER.warning("Merge base is unavailable run_id=%s", run_id, exc_info=True)
            diff_old_sha = None
        try:
            provider_name = VcsProviderName(run.locator.provider)
        except ValueError:
            raise RunFailure("diff_fetch_failed", "Unsupported review source provider") from None
        diff_map = build_diff_map(
            replace(pull_request, base_sha=run.base_sha),
            tuple(vcs_file_from_snapshot(item) for item in stored),
            provider=provider_name,
            repository_id=run.repository_id,
            diff_old_sha=diff_old_sha,
        )
        self._diff_old_sha = diff_map.diff_old_sha
        self._head_sha = diff_map.head_sha
        ignore = apply_ignore(matcher, diff_map, builtin_excluded=self._builtin_excluded)
        diff_map = resolve_unknown_line_counts(
            diff_map, ignore, builtin_excluded=self._builtin_excluded
        )
        # The snapshot path counts an unsupported path and an unresolved identity as
        # technical skips; a legacy run keeps them incomplete (#130 F5, TL-Q3).
        classification = classify_run_diff(stored, diff_map, run_id=str(run_id), ignore=ignore)
        self._file_omissions = classification.file_omissions
        coverage = project_run_coverage(
            stored,
            diff_map,
            ignore=ignore,
            snapshot_path=self._snapshot_for_llm is not None,
            classification=classification,
        )
        # Coverage keeps this ignore. The deny-set below also names binary and generated
        # files so an import of them is withheld; classifying with that set would report
        # those files as ``ignored``.
        classified_ignore = ignore
        # A file the service stored as binary or generated is an exclusion for every
        # consumer, also when an allowed file imports it: its names join the deny-set.
        ignore = replace(
            ignore,
            denied_paths=ignore.denied_paths
            | _service_excluded_names(stored, diff_map, classification),
        )
        self._denied_paths = ignore.denied_paths
        # Only file_omissions proves an ignored file: the deny-set also holds binary and
        # empty names and every name of a file whose identity is unresolved.
        self._ignored_file_paths = _service_excluded_names(
            stored, diff_map, classification, reasons=_IGNORED_FILE_REASONS
        )
        self._binary_file_paths = _service_excluded_names(
            stored, diff_map, classification, reasons=_BINARY_FILE_REASONS
        )
        # The effective exclusion: a mask of the repository, a built-in exclusion of any
        # name of the file, or a binary file. Decided here, so a skip never depends on the
        # optional build. An incomplete file list does not prove that all is excluded.
        if coverage.all_excluded:
            await self._record_nothing_to_review(
                run_id,
                snapshot,
                diff_map.head_sha,
                ContextStatus.ALL_CHANGES_IGNORED,
                digest=diff_map.digest,
                files=len(diff_map.files),
                coverage=coverage,
                classification=classification,
            )
            raise RunSkipped("all_changes_ignored")
        if (
            self._snapshot_for_llm is not None
            and coverage.technical_only
            and not any(item.summary_only for item in stored)
        ):
            # CVS §2.2 and §11: this branch is only technical skips on the snapshot path.
            # It records the context and ends before RAG, the build and every model call;
            # the run is published with the backend result (coverage none), not skipped.
            # A legacy run keeps its model calls. Stored summary_only rows are already
            # excluded here and stop in _summary_only_reason before any model call.
            await self._record_without_text(run_id, snapshot, diff_map, classified_ignore, stored)
            raise NoReviewableText
        reason = self._summary_only_reason(diff_map, stored, coverage, ignore)
        if (
            reason == "no_reviewable_files"
            and self._snapshot_for_llm is not None
            and not any(item.summary_only for item in stored)
            and not self._has_text_outside_exclusions(diff_map, stored, ignore)
        ):
            # CVS §2.2 no-text partial, after both §2.3 triggers: incomplete files (E and T may
            # be beside them) and no analysable text. Published like coverage none, with the
            # backend result (coverage partial), not as summary-only. A legacy run, or rows an
            # earlier attempt flagged, keep the summary-only stop below.
            await self._record_without_text(run_id, snapshot, diff_map, classified_ignore, stored)
            raise NoReviewableText
        if reason is not None:
            # #313: incomplete inventory, the line flag, or residual no_reviewable_files.
            # Coverage and its digest are the rows after the stop's flag, so a withheld
            # file stays an exclusion and a later attempt classifies the same rows.
            # No RAG and no model call. T19 and the legacy technical-only path already
            # returned.
            await self._commit_summary_only(
                run_id, snapshot, diff_map, classified_ignore, stored, reason
            )
            raise SummaryOnlyReview

        rag = await self._open_rag(run_id, run.repository_id, snapshot.prompt_bindings)
        request = {"head_sha": run.head_sha, "policy_snapshot_id": str(snapshot.snapshot_id)}
        payload: ReviewContextPayload | None = None
        async with traced_step(self._trace, run_id, "context.build", request) as step:
            try:
                builder = self._context_builder(run)
                if self._snapshot_for_llm is not None:
                    # R19 (DD7): the snapshot path counts with the counter its profile pins,
                    # as the policy budget and the gateway do; a legacy run keeps the
                    # composition's counter (four characters per token), so its numbers stay.
                    profile = self._snapshot_for_llm.execution_profile
                    builder = builder.with_counter(token_counter_for(profile.counter_version))
                with self._context_budget() if self._context_budget is not None else nullcontext():
                    payload = await builder.execute(
                        diff_map=diff_map,
                        snapshot=snapshot,
                        matcher=matcher,
                        ignore=ignore,
                        token_budget=self._token_budget,
                        rag=None if rag is None else rag.plan,
                    )
                step.response = context_summary(
                    diff_map, payload, pr_base_sha=self._pr_base_sha
                ) | {
                    "coverage": coverage.to_json(),
                    "file_omissions": classification.to_wire(),
                }
            except (PolicyError, RunCancelled, RequiredSourceUnavailable):
                # Policy and required source failures stop even optional enrichment.
                raise
            except Exception as exc:
                if isinstance(exc, RunFailure) and (
                    exc.error_code
                    in {
                        "deadline_exceeded",
                        "bitbucket_review_limit_exceeded",
                        "too_many_files",
                        "pr_diff_too_large",
                    }
                    or exc.rate_limited
                ):
                    raise
                _LOGGER.warning("Review context build failed run_id=%s", run_id, exc_info=True)
                payload = None
                error_payload: dict[str, str] = {
                    "type": type(exc).__name__,
                    "message": str(exc)[:1000],
                }
                if isinstance(exc, RunFailure):
                    error_payload["code"] = exc.error_code
                step.response = {
                    "error": error_payload,
                    "coverage": coverage.to_json(),
                    "file_omissions": classification.to_wire(),
                    "diff": _with_live_base(
                        {"digest": diff_map.digest, "diff_old_sha": diff_map.diff_old_sha},
                        self._pr_base_sha,
                    ),
                }
        if payload is None:
            await self._record_rag(run_id, rag)
            return None
        await self._record_rag(run_id, rag, payload.rag)
        if payload.status is ContextStatus.ALL_CHANGES_IGNORED:
            raise RunSkipped("all_changes_ignored")
        if self._payloads is not None:
            # The attempt's one context.build is also its context_payloads row (#168 part 6).
            # Outside the optional build: a failed write, or a retired origin, ends the attempt
            # before the conventions call.
            await self._payloads.save_context_payload(run_id, step.response)
        self._payload = payload
        return payload

    def _summary_only_reason(
        self,
        diff_map: DiffMap,
        stored: list[DiffSnapshot],
        coverage: RunCoverage,
        ignore: IgnoreResult,
    ) -> str | None:
        """Why this attempt stops before RAG, or None when the model path stays.

        An incomplete file list wins even when the persisted flag is set. Order 2 is the
        store's line counter, not that flag: a retry of residual ``no_reviewable_files``
        stays that reason. The residual stop does not take a legacy technical-only change
        or a legacy unsupported path: those still reach the model.
        """
        if not diff_map.file_list_complete:
            return "diff_inventory_incomplete"
        if over_max_diff_lines(
            stored,
            excluded=lambda item: self.excludes_change(item.filename, item.previous_filename),
        ):
            return "diff_too_large"
        if self._is_residual_no_reviewable_files(diff_map, coverage, ignore):
            return "no_reviewable_files"
        return None

    def _is_residual_no_reviewable_files(
        self, diff_map: DiffMap, coverage: RunCoverage, ignore: IgnoreResult
    ) -> bool:
        """Bucket counts stay aligned with ``BuildReviewContext.execute``'s early split
        between ``all_changes_ignored`` and ``no_reviewable_files``.
        """
        if coverage.technical_only:
            return False
        if self._snapshot_for_llm is None and any(
            file.omission_reason in _LEGACY_MODEL_OMISSIONS for file in diff_map.files
        ):
            return False
        allowed = 0
        ignored = 0
        withheld = 0
        for file in diff_map.files:
            names = [item for item in (file.old_path, file.new_path) if item]
            if file.omission_reason is not None:
                withheld += 1
            elif ignore.decision_for(file.file_id) is not None or any(
                item in ignore.denied_paths or self._builtin_excluded(item) for item in names
            ):
                ignored += 1
            elif not has_reviewable_hunks(file):
                withheld += 1
            else:
                allowed += 1
        if allowed or not diff_map.files:
            return False
        pure_ignore = ignored > 0 and withheld == 0
        return not pure_ignore

    def _has_text_outside_exclusions(
        self, diff_map: DiffMap, stored: list[DiffSnapshot], ignore: IgnoreResult
    ) -> bool:
        """Whether a file that is neither E nor T keeps a hunk row: analysable text (CVS §2.2).

        A truncated patch keeps the rows it has, so its file is not no-text partial even
        though it is not anchorable. A stored omission (binary, generated, too_large,
        missing_patch, empty_file) or an unusable name is never text here.
        """
        for item, file in zip(stored, diff_map.files, strict=True):
            names = [name for name in (file.old_path, file.new_path) if name]
            if (
                item.omission_reason is not None
                or file.omission_reason is not None
                or ignore.decision_for(file.file_id) is not None
                or any(
                    name in ignore.denied_paths or self._builtin_excluded(name) for name in names
                )
            ):
                continue
            if any(hunk.rows for hunk in file.hunks):
                return True
        return False

    async def _record_without_text(
        self,
        run_id: UUID,
        snapshot: PolicySnapshot,
        diff_map: DiffMap,
        ignore: IgnoreResult,
        stored: list[DiffSnapshot],
    ) -> None:
        """Record ``context.build`` and its ``context_payloads`` row for a backend result.

        Coverage none (technical skips only) and no-text partial both end the attempt after
        this record and before RAG, the build and every model call (CVS §2.2). When a
        payload store is attached, stored ``review_patch`` values (such as empty-hunk
        truncated rows) are cleared in the same transaction as ``context_payloads`` so
        ``checked_paths`` never includes them; a stage without a payload store records the
        rows it already holds.
        """

        def summarize(rows: list[DiffSnapshot]) -> dict[str, Any]:
            row_classification = classify_run_diff(
                rows, diff_map, run_id=str(run_id), ignore=ignore
            )
            coverage = project_run_coverage(
                rows,
                diff_map,
                ignore=ignore,
                snapshot_path=self._snapshot_for_llm is not None,
                classification=row_classification,
            )
            return self._nothing_to_review_response(
                ContextStatus.NO_REVIEWABLE_TEXT,
                digest=diff_map.digest,
                files=len(diff_map.files),
                coverage=coverage,
                classification=row_classification,
                diff_map=diff_map,
                ignored_files=sum(coverage.exclusion_counts.values()),
            )

        if self._payloads is None:
            response = summarize(stored)
        else:
            response = await self._payloads.save_without_text_payload(run_id, summarize)
        request = {"head_sha": diff_map.head_sha, "policy_snapshot_id": str(snapshot.snapshot_id)}
        async with traced_step(self._trace, run_id, "context.build", request) as step:
            step.response = response

    async def _commit_summary_only(
        self,
        run_id: UUID,
        snapshot: PolicySnapshot,
        diff_map: DiffMap,
        ignore: IgnoreResult,
        stored: list[DiffSnapshot],
        reason: str,
    ) -> dict[str, Any]:
        """Flag reviewable rows, then record coverage of the reloaded rows.

        The store marks, flushes, reloads and writes ``context_payloads`` in one
        transaction. Coverage is hashed from that reload, so publication does not guess
        the pre-mark patch. A payload store is required so a summary-only stop is never
        dropped silently.
        """

        if self._payloads is None:
            raise RuntimeError("summary-only stop requires a payloads store")

        def summarize(rows: list[DiffSnapshot]) -> dict[str, Any]:
            row_classification = classify_run_diff(
                rows, diff_map, run_id=str(run_id), ignore=ignore
            )
            marked = coverage_published_for_summary_only(
                project_run_coverage(
                    rows,
                    diff_map,
                    ignore=ignore,
                    snapshot_path=self._snapshot_for_llm is not None,
                    classification=row_classification,
                )
            )
            return self._nothing_to_review_response(
                ContextStatus.SUMMARY_ONLY,
                digest=diff_map.digest,
                files=len(diff_map.files),
                coverage=marked,
                classification=row_classification,
                diff_map=diff_map,
                ignored_files=sum(marked.exclusion_counts.values()),
                reason=reason,
                summary_only_stop=True,
            )

        response = await self._payloads.save_summary_only_stop(run_id, summarize)
        request = {"head_sha": diff_map.head_sha, "policy_snapshot_id": str(snapshot.snapshot_id)}
        async with traced_step(self._trace, run_id, "context.build", request) as step:
            step.response = response
        return response

    def _nothing_to_review_response(
        self,
        status: ContextStatus,
        *,
        digest: str | None,
        files: int,
        coverage: RunCoverage | None = None,
        classification: RunDiffClassification | None = None,
        diff_map: DiffMap | None = None,
        ignored_files: int | None = None,
        reason: str | None = None,
        summary_only_stop: bool = False,
    ) -> dict[str, Any]:
        """``context.build`` for a change the context is not built for.

        The skips (``no_changes``, ``all_changes_ignored``) keep ``{digest, files}`` and count
        every file as ignored. A change without reviewable text (#130 F5) and a summary-only
        stop (#313) pass ``diff_map``: the diff also names the old side and the inventory,
        and ``ignored_files`` counts the exclusions. ``reason`` overrides ``status`` when the
        summary-only stop is not the status word itself; ``summary_only_stop`` marks the stage
        stop explicitly (#627).
        """
        known: dict[str, Any] = {"digest": digest, "files": files}
        if diff_map is not None:
            known |= _diff_pins(diff_map)
        response: dict[str, Any] = {
            "status": status.value,
            "reason": status.value if reason is None else reason,
            "diff": _with_live_base(known, self._pr_base_sha),
            "ignored_files": files if ignored_files is None else ignored_files,
            "blocks": [],
            "file_omissions": {} if classification is None else classification.to_wire(),
        }
        if summary_only_stop:
            response["summary_only_stop"] = True
        if coverage is not None:
            response["coverage"] = coverage.to_json()
        return response

    async def _record_nothing_to_review(
        self,
        run_id: UUID,
        snapshot: PolicySnapshot,
        head_sha: str,
        status: ContextStatus,
        *,
        digest: str | None,
        files: int,
        coverage: RunCoverage | None = None,
        classification: RunDiffClassification | None = None,
        diff_map: DiffMap | None = None,
        ignored_files: int | None = None,
        reason: str | None = None,
    ) -> dict[str, Any]:
        """Record ``context.build`` for a change the context is not built for; return it."""
        response = self._nothing_to_review_response(
            status,
            digest=digest,
            files=files,
            coverage=coverage,
            classification=classification,
            diff_map=diff_map,
            ignored_files=ignored_files,
            reason=reason,
        )
        request = {"head_sha": head_sha, "policy_snapshot_id": str(snapshot.snapshot_id)}
        async with traced_step(self._trace, run_id, "context.build", request) as step:
            step.response = response
        return response

    async def _open_rag(
        self, run_id: UUID, repository_id: UUID, prompt: PromptBindings
    ) -> _RagStep | None:
        """Open the RAG index of the repository; a build it requests is never waited for.

        Optional like the build: a policy error, a cancel and the deadline stop the
        attempt, any other failure is kept as ``{error}`` and the review goes on without RAG.
        """
        if self._rag is None:
            return None
        started_at = datetime.now(UTC)
        started = time.monotonic()
        request: dict[str, Any]
        response: dict[str, Any]
        plan: RagPlan | None = None
        try:
            readiness = await self._rag.execute(repository_id)
        except (PolicyError, RunCancelled):
            raise
        except Exception as exc:
            if isinstance(exc, RunFailure) and exc.error_code == "deadline_exceeded":
                raise
            _LOGGER.warning("RAG readiness gate failed run_id=%s", run_id, exc_info=True)
            request = dict.fromkeys(
                ("index_status", "indexed_commit_sha", "default_head_sha", "stale")
            )
            response = {"error": {"type": type(exc).__name__, "message": str(exc)[:1000]}}
        else:
            found = _rag_readiness(readiness, prompt)
            if found is None:
                return None
            request, response, plan = found
        duration_ms = int((time.monotonic() - started) * 1000)
        return _RagStep(request, response, started_at, duration_ms, plan)

    async def _record_rag(
        self, run_id: UUID, step: _RagStep | None, stats: RagStats | None = None
    ) -> None:
        """Record ``context.rag`` once per attempt, right after the stage's ``context.build``,
        also when the build failed and was caught."""
        if step is None or self._trace is None:
            return
        response = step.response
        if step.plan is not None and stats is not None:
            response = _rag_used(stats)
        await self._trace.record(
            run_id, "context.rag", step.request, response, step.started_at, step.duration_ms
        )
