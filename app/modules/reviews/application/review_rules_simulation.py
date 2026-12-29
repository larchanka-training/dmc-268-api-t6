"""Review the pasted code of a rules simulation (#311): the snapshot path of a run, no Run.

``ExecuteReviewRun`` does the review itself, so the prompt, the checks of every finding, the
verifier and the post-processing are those of a pull request. This module gives it the pasted
file in place of a stored diff and the posted text in place of ``.review/rules.md``, and keeps
the result instead of publishing it. Nothing of the repository is read but the versions a new
run would pin.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Protocol
from uuid import UUID, uuid4

from app.modules.reviews.application.ast_symbols import (
    AstFacts,
    ParseRequest,
    SourceParser,
    SuggestionParser,
    language_for_path,
)
from app.modules.reviews.application.claim_verifier import ClaimSyntaxInspector
from app.modules.reviews.application.conventions import CachedConventions, GeneratedConventions
from app.modules.reviews.application.coverage_model import RunCoverage
from app.modules.reviews.application.execute_review import (
    ExecuteReviewRun,
    PullRequestMetaSource,
    ReviewModel,
    ReviewPromptInput,
    ReviewReply,
)
from app.modules.reviews.application.findings_post_processor import FindingsPostProcessor
from app.modules.reviews.application.get_run_diff import (
    over_max_diff_lines,
    review_files_from_snapshots,
)
from app.modules.reviews.application.llm import LlmErrorCode, RunCallContext
from app.modules.reviews.application.pasted_change import (
    NULL_REVISION,
    PastedChange,
    git_blob_oid,
    pasted_code,
    pasted_diff,
)
from app.modules.reviews.application.policy_documents import missing_document, normalize_document
from app.modules.reviews.application.policy_errors import PolicyError, PolicyErrorCode
from app.modules.reviews.application.policy_snapshot import (
    AGENTS_DOCUMENT_PATH,
    RULES_DOCUMENT_PATH,
    ExecutionProfile,
    PolicySnapshot,
    PromptBindings,
)
from app.modules.reviews.application.prepare_policy_snapshot import (
    RunPolicyPins,
    build_policy_snapshot,
)
from app.modules.reviews.application.prompt_budget import prompt_tokens, token_counter_for
from app.modules.reviews.application.prompt_builder import (
    ChangedFile,
    PullRequestMeta,
    RepoConventions,
    ReviewContext,
    ReviewRule,
)
from app.modules.reviews.application.reflection_pass import ReflectionPass
from app.modules.reviews.application.review_ignore import (
    IgnoreMatcher,
    IgnorePolicy,
    apply_ignore,
    parse_review_ignore,
)
from app.modules.reviews.application.review_output import (
    FindingVerdict,
    NoModelAnswer,
    ReviewFinding,
    ReviewFindingV2,
    VerifiedReviewOutput,
    coerce_dropped_findings,
    parse_review_output,
)
from app.modules.reviews.application.review_path import ReviewBinding
from app.modules.reviews.application.rules_simulation import (
    RulesSimulation,
    RulesSimulationMode,
    RulesSimulationRequest,
    SimulationContext,
    SimulationFinding,
    SimulationRequirement,
    SimulationRules,
    SimulationStopReason,
    simulation_call_context,
)
from app.modules.reviews.application.run_coverage import project_run_coverage
from app.modules.reviews.application.run_failures import RunFailure
from app.modules.reviews.application.store_review_output import AcceptedReviewCheckpoint
from app.modules.reviews.application.suggestion_validator import validate_review_suggestions
from app.modules.reviews.application.vcs_diff import is_generated_path

logger = logging.getLogger(__name__)

# What the prompt says instead of the author, title and branches of a pull request.
_PLAYGROUND = "rules playground"
_SERVICE_DEFAULTS = "service-defaults"


@dataclass(frozen=True)
class SimulationPins:
    """The versions a new run of the repository would pin now, and whose budget it spends."""

    workspace_id: UUID
    provider: str
    # The text of the review prompt that ``prompt_bindings`` pins.
    system: str
    # The service defaults and their version.
    rules: tuple[ReviewRule, ...]
    service_defaults_rule_version_id: UUID
    defaults_checksum: str
    prompt_bindings: PromptBindings

    @property
    def binding(self) -> ReviewBinding:
        """The review prompt and the provider, as ``ExecuteReviewRun`` checks them for a run."""
        return ReviewBinding(
            self.prompt_bindings.review_system_id,
            self.prompt_bindings.review_system_key,
            self.prompt_bindings.review_system_version,
            self.provider,
        )


class SimulationPinsSource(Protocol):
    async def load(self, repository_id: UUID) -> SimulationPins | None:
        """``None`` when the repository has no active rules or prompts: no run could start."""
        ...


# The reviewer and the verifier of one simulation, bound to its spend and deadline.
type SimulationModels = Callable[
    [RunCallContext, PullRequestMetaSource], tuple[ReviewModel, ReflectionPass]
]


@dataclass(frozen=True)
class SimulationReview:
    """The findings a pull request would get, inline ones first.

    ``stop_reason`` says why no model was asked.
    """

    findings: tuple[SimulationFinding, ...]
    coverage: RunCoverage
    stop_reason: SimulationStopReason | None = None
    context: SimulationContext | None = None


class SimulationParser(SourceParser, SuggestionParser, Protocol):
    """Reads the pasted code in an isolated process, one of each instance."""


class ReviewRulesSimulation:
    """Review one pasted file; a failure is raised with the error code of a run."""

    def __init__(
        self,
        pins: SimulationPinsSource,
        models: SimulationModels,
        *,
        execution_profile: ExecutionProfile,
        parser: Callable[[], SimulationParser],
        claim_syntax: ClaimSyntaxInspector | None = None,
    ) -> None:
        self._pins = pins
        self._models = models
        self._execution_profile = execution_profile
        self._parser = parser
        self._claim_syntax = claim_syntax

    async def execute(
        self, simulation: RulesSimulation, request: RulesSimulationRequest
    ) -> SimulationReview:
        pins = await self._pins.load(request.repository_id)
        if pins is None:
            raise RunFailure("internal_error", "the repository has no active rules or prompts")
        if not pins.binding.takes_snapshot_path:
            # A run on such a prompt takes the legacy path, which never reads the pasted rules.
            raise PolicyError(
                PolicyErrorCode.SNAPSHOT_INTEGRITY_ERROR,
                "The active review prompt does not read repository rules",
            )
        read = pasted_diff if request.mode is RulesSimulationMode.DIFF else pasted_code
        change = read(request.repository_id, request.path, request.content)
        snapshot, ignore = self._policy(simulation, request, pins)

        ignored = apply_ignore(
            IgnoreMatcher(ignore), change.diff_map, builtin_excluded=is_generated_path
        )
        coverage = project_run_coverage(
            [change.file], change.diff_map, ignore=ignored, snapshot_path=True
        )
        if coverage.all_excluded:
            return SimulationReview((), coverage, "all_changes_ignored")
        # With a predicate the limit counts changed lines, as the context stage of a run does.
        if over_max_diff_lines([change.file], excluded=lambda file: False):
            return SimulationReview((), coverage, "diff_too_large")

        source = _PastedReviewInput(change, pins, snapshot)
        result = _SimulationResult(change, request, pins, coverage, self._parser)
        model, reflection_pass = self._models(
            simulation_call_context(simulation, pins.workspace_id), source
        )
        recorded = _RecordedModel(model)
        await ExecuteReviewRun(
            source,
            source,
            recorded,
            result,
            reflection_pass=reflection_pass,
            claim_syntax=self._claim_syntax,
        ).execute(simulation.id)
        if result.review is None or recorded.sent is None:
            raise RunFailure("internal_error", "the review of the simulation has no result")
        return replace(
            result.review,
            context=await _simulation_context(recorded.sent, snapshot, request, self._parser),
        )

    def _policy(
        self, simulation: RulesSimulation, request: RulesSimulationRequest, pins: SimulationPins
    ) -> tuple[PolicySnapshot, IgnorePolicy]:
        raw = request.rules_md.encode("utf-8")
        rules = (
            normalize_document(RULES_DOCUMENT_PATH, raw, blob_oid=git_blob_oid(raw))
            if raw
            else missing_document(RULES_DOCUMENT_PATH)
        )
        ignore = parse_review_ignore(rules.text)
        snapshot = build_policy_snapshot(
            RunPolicyPins(
                run_id=simulation.id,
                repository_id=request.repository_id,
                policy_base_sha=NULL_REVISION,
                service_defaults_rule_version_id=pins.service_defaults_rule_version_id,
                defaults_checksum=pins.defaults_checksum,
                prompt_bindings=pins.prompt_bindings,
                execution_profile=self._execution_profile,
            ),
            rules=rules,
            # The playground is detached from the repository: its AGENTS.md is never read.
            agents=missing_document(AGENTS_DOCUMENT_PATH),
            ignore=ignore,
            snapshot_id=uuid4(),
        )
        return snapshot, ignore


class _PastedReviewInput:
    """What ``ExecuteReviewRun`` reads of a run and its pull request, from a paste."""

    def __init__(
        self, change: PastedChange, pins: SimulationPins, snapshot: PolicySnapshot
    ) -> None:
        self._change = change
        self._pins = pins
        self._snapshot = snapshot

    async def prepare(self, run_id: UUID) -> GeneratedConventions:
        """No conventions: they describe the repository, and their model call is not made."""
        return GeneratedConventions(
            CachedConventions(
                repository_id=self._snapshot.repository_id,
                agents_md_sha=None,
                prompt_version_id=self._snapshot.snapshot_id,
                key_patterns=(),
                recommendations=(),
                languages={},
            ),
            agents_md=None,
            cache_hit=False,
        )

    async def get_review_prompt_input(
        self, run_id: UUID, conventions: GeneratedConventions
    ) -> ReviewPromptInput:
        changed, omitted = review_files_from_snapshots([self._change.file])
        return ReviewPromptInput(
            system=self._pins.system,
            rules=self._pins.rules,
            agents_md=None,
            conventions=RepoConventions((), ()),
            changed_files=changed,
            omitted_files=omitted,
            policy_snapshot=self._snapshot,
            review_binding=self._pins.binding,
        )

    async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta:
        return PullRequestMeta(
            title=_PLAYGROUND,
            description=None,
            author=_PLAYGROUND,
            source_branch=_PLAYGROUND,
            target_branch=_PLAYGROUND,
            labels=(),
            files_changed=1,
            lines_added=self._change.file.additions,
            lines_removed=self._change.file.deletions,
            is_draft=False,
            is_fork=False,
            head_sha=self._change.diff_map.head_sha,
            diff_old_sha=self._change.diff_map.diff_old_sha,
        )


class _RecordedModel:
    """The reviewer of a simulation, and the context its model was given."""

    def __init__(self, model: ReviewModel) -> None:
        self.sent: ReviewContext | None = None
        self._model = model

    async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta | None:
        return await self._model.get_pull_request_meta(run_id)

    async def draft_review(
        self, *, context: ReviewContext
    ) -> Mapping[str, object] | str | bytes | ReviewReply:
        reply = await self._model.draft_review(context=context)
        # The adapter cuts the context to the input budget of its model and says so in its reply.
        self.sent = reply.context if isinstance(reply, ReviewReply) else context
        return reply


async def _simulation_context(
    sent: ReviewContext,
    snapshot: PolicySnapshot,
    request: RulesSimulationRequest,
    parser: Callable[[], SimulationParser],
) -> SimulationContext:
    # Empty when not one line of the paste fitted the input budget.
    shown = sent.changed_files
    symbols, imports = _shown_names(await _pasted_facts(request, parser), shown)
    counter = token_counter_for(snapshot.execution_profile.counter_version)
    rules = [SimulationRules(_SERVICE_DEFAULTS, snapshot.defaults_checksum)]
    if snapshot.rules.raw_sha256 is not None:
        rules.insert(0, SimulationRules(RULES_DOCUMENT_PATH, snapshot.rules.raw_sha256))
    return SimulationContext(
        language=shown[0].language if shown else None,
        # Renders the prompt again: off the event loop, as the adapter does it.
        tokens=await asyncio.to_thread(prompt_tokens, sent, counter),
        rules=tuple(rules),
        symbols=symbols,
        imports=imports,
    )


def _shown_names(
    facts: AstFacts | None, shown: tuple[ChangedFile, ...]
) -> tuple[tuple[str, ...] | None, tuple[str, ...] | None]:
    """The top-level symbols and the imported modules of the lines the model was shown."""
    if facts is None:
        return None, None
    # A line of the model's file is a line of the paste: only code pasted whole has facts.
    last_line = max((line.number for file in shown for line in file.lines), default=0)
    symbols = _unique(
        symbol.name
        for symbol in facts.symbols
        if symbol.enclosing is None and symbol.declaration_range.start_line <= last_line
    )
    return symbols, _unique(item.module for item in facts.imports if item.line <= last_line)


def _unique(names: Iterable[str | None]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(name for name in names if name))


async def _pasted_facts(
    request: RulesSimulationRequest, open_parser: Callable[[], SimulationParser]
) -> AstFacts | None:
    """What the pasted file declares and imports; ``None`` for a diff, which is not a file."""
    language = language_for_path(request.path)
    if language is None or request.mode is not RulesSimulationMode.CODE:
        return None
    source = ParseRequest(request.path, language, request.content.encode("utf-8"))
    try:
        # Not the parser of the suggestions: an instance has one CPU budget for all it parses.
        parser = open_parser()
        try:
            parsed = await parser.parse_many((source,))
        finally:
            await parser.aclose()
    except Exception as error:
        # The review is paid for: it is kept without the symbols. The message may quote the paste.
        logger.warning("Pasted code was not parsed error_type=%s", type(error).__name__)
        return None
    facts = parsed[source.key]
    return facts if isinstance(facts, AstFacts) else None


class _SimulationResult:
    """The publisher of a simulation: post-processes the answer as a run does and keeps it."""

    def __init__(
        self,
        change: PastedChange,
        request: RulesSimulationRequest,
        pins: SimulationPins,
        coverage: RunCoverage,
        parser: Callable[[], SuggestionParser],
    ) -> None:
        self.review: SimulationReview | None = None
        self._change = change
        self._request = request
        self._pins = pins
        self._coverage = coverage
        self._parser = parser

    async def resume_finalized(self, run_id: UUID) -> None:
        return None

    async def load_accepted_output(self, run_id: UUID) -> AcceptedReviewCheckpoint | None:
        return None

    async def checkpoint_candidates(self, *args: object, **kwargs: object) -> bool:
        """A simulation has one attempt: there is no retry to resume from a checkpoint."""
        return True

    async def execute(self, run_id: UUID, raw_output: Mapping[str, object] | str | bytes) -> bool:
        if isinstance(raw_output, NoModelAnswer):
            # A run publishes incomplete coverage; no findings here would read as clean code.
            raise RunFailure(
                LlmErrorCode.CONTEXT_OVERFLOW.value, "the pasted code does not fit the model"
            )
        # CONTRACT: the snapshot path hands over the output its reflection pass verified.
        assert isinstance(raw_output, VerifiedReviewOutput)
        whole_file = self._request.mode is RulesSimulationMode.CODE
        # Opened here: a review that fails before its answer leaves no parser process behind.
        parser = self._parser()
        try:
            output = await validate_review_suggestions(
                parse_review_output(raw_output),
                diff_map=self._change.diff_map,
                parser=parser,
                # The text of the new side; a diff shows only parts of it.
                preloaded_blobs={self._request.path: self._request.content.encode("utf-8")}
                if whole_file
                else None,
                run_id=run_id,
            )
        finally:
            await parser.aclose()
        processed = FindingsPostProcessor.from_default_patterns().process(
            output,
            diff_map=self._change.diff_map,
            checked_paths=frozenset({self._request.path}),
            rule_names=frozenset(rule.name for rule in self._pins.rules),
            allowed_v2_rules=raw_output.allowed_v2_rules,
            pre_dropped=coerce_dropped_findings(run_id, raw_output.dropped_findings),
            coverage=self._coverage,
            incomplete_paths=raw_output.incomplete_paths,
        )
        self.review = SimulationReview(
            tuple(
                # A position is the index in the verified output, as ``verdicts`` counts it.
                _simulation_finding(item.finding, raw_output.verdicts.get(item.position))
                for item in (*processed.inline, *processed.body_only)
            ),
            processed.coverage or self._coverage,
        )
        return True


def _simulation_finding(
    finding: ReviewFinding | ReviewFindingV2, verdict: FindingVerdict | None
) -> SimulationFinding:
    return SimulationFinding(
        path=finding.path,
        line=finding.line,
        start_line=finding.start_line,
        severity=finding.severity,
        category=finding.category,
        title=finding.title,
        body=finding.body,
        suggestion=finding.suggestion,
        confidence=finding.confidence,
        rule_name=finding.rule_name,
        verification=None if verdict is None else verdict.status,
        requirement_refs=None
        if verdict is None
        else tuple(
            # Without the block: the only document a simulation shows is ``rules_md``.
            SimulationRequirement(ref.start_line, ref.end_line, ref.check_id)
            for ref in verdict.requirement_refs
        ),
    )
