"""The Reflection Pass verifier engine (CONTEXT_AND_VERIFICATION_SPEC §7).

Performs a mandatory secondary LLM verification pass over candidate review findings
prior to publication, as specified in CONTEXT_AND_VERIFICATION_SPEC.md §7.
"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import timedelta
from functools import cached_property
from hashlib import sha256
from importlib.resources import files
from typing import TYPE_CHECKING, Annotated, Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.modules.reviews.application.claim_verifier import (
    ClaimSyntaxInspector,
    audit_candidate_claim,
    collect_context_blocks,
    extract_full_source_bytes,
)
from app.modules.reviews.application.claim_verifier import (
    VerificationStatus as VerificationStatus,
)
from app.modules.reviews.application.context_provenance import SourceRole
from app.modules.reviews.application.policy_errors import PolicyError, PolicyErrorCode
from app.modules.reviews.application.policy_snapshot import (
    RULES_DOCUMENT_PATH,
    CallManifest,
    ManifestBlock,
)
from app.modules.reviews.application.prompt_budget import (
    TokenCounter,
    file_priority,
    send_budget_for,
    token_counter_for,
    validate_execution_profile_versions,
    verify_provenance_pre_send_guard,
)
from app.modules.reviews.application.prompt_builder import (
    ChangedFile,
    PromptBuilder,
    ReviewContext,
    ReviewRule,
    _calculate_shown_ranges,
    file_block_id,
    get_rule_check_ids,
    render_context_excerpts,
    render_retrieved_excerpts,
    xml_attribute,
    xml_text,
)
from app.modules.reviews.application.review_context import definitions_read_by
from app.modules.reviews.application.review_output import (
    EvidenceRef,
    RequirementRef,
    ReviewFindingV2,
    RuleLineRef,
)
from app.modules.reviews.application.run_failures import RunCancelled, RunFailure

if TYPE_CHECKING:
    from app.modules.reviews.application.review_context import ContextBlock, RetrievedBlock

_LOGGER = logging.getLogger(__name__)
_STRICT = ConfigDict(extra="forbid", strict=True)
# The longest provider Retry-After a verifier failure carries: one day, as the other
# Retry-After caps (code_index, rules-status).
_MAX_RETRY_AFTER_S = 86_400.0
# The most reference errors one verifier answer reports: the gateway's cap on validator errors.
_MAX_ANSWER_ERRORS = 20
# The most unknown candidate ids the 1:1 mismatch error names; the rest are only counted.
_MAX_UNKNOWN_IDS = 5
_SERVICE_DEFAULTS_PREFIX = "service-defaults:"
# The policy block of each document a ``rule_name`` may name (``PromptBuilder`` renders them):
# its block id and its source kind.
_POLICY_SOURCES = {
    ".review/rules.md": ("policy-rules", "repository_rules"),
    "AGENTS.md": ("policy-agents", "project_conventions_document"),
}


class VerificationDecision(BaseModel):
    """The verifier's judgment on one candidate review finding."""

    model_config = _STRICT

    candidate_id: Annotated[str, Field(min_length=1, max_length=64)]
    status: VerificationStatus
    reason: Annotated[str, Field(min_length=1, max_length=600)]
    evidence_refs: Annotated[list[EvidenceRef], Field(max_length=8)]
    requirement_refs: Annotated[list[RequirementRef], Field(max_length=8)]

    @model_validator(mode="after")
    def validate_status_evidence(self) -> VerificationDecision:
        if self.status in {"supported", "contradicted"} and len(self.evidence_refs) < 1:
            raise ValueError(f"status '{self.status}' requires at least 1 evidence_ref")
        return self


class VerificationOutput(BaseModel):
    """Closed output of the reflection verifier model."""

    model_config = _STRICT

    decisions: Annotated[list[VerificationDecision], Field(min_length=1, max_length=10)]


class VerificationError(Exception):
    """Base error for reflection pass verifier failures."""

    error_code: str = "verification_invalid_output"


class VerificationInvalidOutputError(ValueError, VerificationError):
    """The verifier model output did not satisfy the VerificationOutput schema or constraints."""

    error_code: str = "verification_invalid_output"


class VerificationUnavailableError(RuntimeError, VerificationError):
    """The verifier model call failed due to timeout or provider unavailability."""

    error_code: str = "verification_unavailable"


@dataclass(frozen=True)
class CandidateFindingItem:
    """One candidate finding paired with its durable candidate ID."""

    candidate_id: str
    finding: ReviewFindingV2


@dataclass(frozen=True)
class VerifierPrompt:
    """The system message and input envelope for the verifier model."""

    system: str
    user: str


@dataclass(frozen=True)
class VerifierReply:
    """A verifier answer plus the manifest ``call_id`` of the call that produced it."""

    output: Mapping[str, Any] | str | bytes
    accepted_call_id: uuid.UUID | None = None
    # That call's stored manifest (``context_manifests``); None without a manifest store.
    manifest_id: uuid.UUID | None = None
    # That call's manifest (the base, repair or fallback one); None checks the base manifest.
    accepted_manifest: CallManifest | None = None


@dataclass(frozen=True)
class VerificationRecord:
    """The verifier's decisions and the ``llm.verify`` request fields (PIPELINE_SPEC:177)."""

    decisions: tuple[VerificationDecision, ...]
    # The candidate ids sent to the verifier, in prompt order.
    candidate_ids: tuple[str, ...]
    accepted_call_id: uuid.UUID | None = None
    manifest_id: uuid.UUID | None = None
    # Candidate id -> the rules lines its decision cites; what a GitHub comment links to (#465).
    rule_line_refs: Mapping[str, RuleLineRef] = field(default_factory=dict)


# The reference checks of a schema-valid verifier answer against the manifest of the call that
# produced it: ``verification_answer_errors`` bound to the candidates and the context.
type VerifierAnswerCheck = Callable[[VerificationOutput, CallManifest], list[str]]


class VerifierModel(Protocol):
    """Protocol for the injected verifier model provider.

    ``manifest`` describes the blocks of ``user_prompt``; ``context`` is the review context
    the candidates came from, for the pre-send guard of repair and fallback calls. ``check``
    returns the reference errors of an answer against its call's manifest; a model with
    recovery repairs or falls back on them (PIPELINE_SPEC §4.5).
    """

    async def verify(
        self,
        *,
        system_prompt: str,
        user_prompt: str,
        manifest: CallManifest,
        context: ReviewContext,
        check: VerifierAnswerCheck | None = None,
    ) -> VerifierReply | Mapping[str, Any] | str | bytes: ...


@runtime_checkable
class VerifierWindow(Protocol):
    """A verifier model that knows its route's prompt window (R10).

    The window caps every verification send budget; a model without it (eval, fakes) is
    fitted to the execution profile alone.
    """

    def max_prompt_tokens(self) -> int: ...


def _ref_is_shown(
    ref: EvidenceRef, shown_ranges: Mapping[str, tuple[tuple[int, int], ...]]
) -> bool:
    """True when ``ref`` sits inside one range the fit actually rendered."""
    ranges = shown_ranges.get(ref.block_id)
    if not ranges:
        return False
    return any(start <= ref.start_line and ref.end_line <= end for start, end in ranges)


def _shown_ranges(
    files: tuple[ChangedFile, ...],
    excerpts: tuple[ContextBlock, ...],
    retrieved: tuple[RetrievedBlock, ...],
) -> dict[str, tuple[tuple[int, int], ...]]:
    """Shown line ranges by block id, the same ranges the verifier manifest records.

    A diff file contributes ``_calculate_shown_ranges`` (RIGHT-side lines only). An excerpt
    or a RAG block contributes its source ranges, and only when the fit kept the block.
    """
    shown = {file_block_id(file.path): _calculate_shown_ranges(file.lines) for file in files}
    for excerpt in excerpts:
        shown[excerpt.block_id] = tuple(
            (item.start_line, item.end_line) for item in excerpt.source.ranges
        )
    for block in retrieved:
        shown[block.block_id] = tuple(
            (item.start_line, item.end_line) for item in block.source.ranges
        )
    return shown


def _attributed_check_id(rule_name: str | None) -> str | None:
    """The check id of a ``service-defaults:<id>`` attribution, else None."""
    if rule_name is None or not rule_name.startswith(_SERVICE_DEFAULTS_PREFIX):
        return None
    return rule_name.removeprefix(_SERVICE_DEFAULTS_PREFIX)


def _attributed_requirement(rule_name: str) -> dict[str, str]:
    """The ``requirement_ref`` ids a verdict on this rule must cite (RULES_FORMAT_SPEC §8.2).

    Two sources may state the same requirement, and the verifier then cites the wrong one
    (#596). Empty for a name outside the v2 attribution values.
    """
    check_id = _attributed_check_id(rule_name)
    if check_id is not None:
        return {"block_id": "service-defaults", "check_id": check_id}
    source = _POLICY_SOURCES.get(rule_name)
    return {} if source is None else {"block_id": source[0]}


def _rule_attribution_xml(rule_name: str) -> str:
    attributes = {"name": rule_name, **_attributed_requirement(rule_name)}
    rendered = " ".join(f'{key}="{xml_attribute(value)}"' for key, value in attributes.items())
    return f"<rule_attribution {rendered} />\n"


def _candidate_xml(
    cand: CandidateFindingItem,
    *,
    shown_ranges: Mapping[str, tuple[tuple[int, int], ...]] | None,
) -> str:
    """One candidate as the verifier sees it.

    ``shown_ranges`` drops evidence the fit did not keep (CVS §5.2): a ref whose block is
    absent, or whose lines are not inside one shown range, is not something the model can
    copy. ``None`` keeps every ref. The mandatory floor passes an empty map, because it
    shows no code yet.
    """
    finding = cand.finding
    suggestion = (
        f"<suggestion>{xml_text(finding.suggestion)}</suggestion>\n"
        if finding.suggestion is not None
        else ""
    )
    rule = _rule_attribution_xml(finding.rule_name) if finding.rule_name is not None else ""
    refs = finding.evidence_refs
    if shown_ranges is not None:
        refs = [ref for ref in refs if _ref_is_shown(ref, shown_ranges)]
    evidence = ""
    if refs:
        refs_xml = "\n".join(
            f'  <ref block_id="{xml_attribute(ref.block_id)}" '
            f'start_line="{ref.start_line}" end_line="{ref.end_line}" />'
            for ref in refs
        )
        evidence = f"<evidence_refs>\n{refs_xml}\n</evidence_refs>\n"
    start = f'start_line="{finding.start_line}" ' if finding.start_line is not None else ""
    return (
        f'<candidate candidate_id="{xml_attribute(cand.candidate_id)}" '
        f'path="{xml_attribute(finding.path)}" '
        f"{start}"
        f'line="{finding.line}" '
        f'category="{xml_attribute(finding.category)}" '
        f'severity="{xml_attribute(finding.severity)}">\n'
        f"<title>{xml_text(finding.title)}</title>\n"
        f"<body>{xml_text(finding.body)}</body>\n"
        f"{suggestion}"
        f"{rule}"
        f"{evidence}"
        f"</candidate>"
    )


def _candidates_xml(parts: list[str]) -> str:
    findings = "\n".join(parts)
    return f'<candidate_findings count="{len(parts)}">\n{findings}\n</candidate_findings>'


def _verifier_code_context(
    files: tuple[ChangedFile, ...],
    excerpts: tuple[ContextBlock, ...] = (),
    retrieved: tuple[RetrievedBlock, ...] = (),
) -> str:
    """The verifier's code: the changed files, then the excerpts and the RAG blocks the
    candidates cite."""
    parts = [PromptBuilder.render_changed_files(files, include_block_id=True)]
    if excerpts:
        parts.append(render_context_excerpts(excerpts))
    if retrieved:
        parts.append(render_retrieved_excerpts(retrieved))
    return "<code_context>\n" + "\n".join(parts) + "\n</code_context>"


def _protected_lines(
    files: tuple[ChangedFile, ...], candidates: tuple[CandidateFindingItem, ...]
) -> dict[str, set[int]]:
    """The changed-file lines each candidate stands on or cites, by path."""
    protected_lines: dict[str, set[int]] = {}
    for cand in candidates:
        s = protected_lines.setdefault(cand.finding.path, set())
        s.add(cand.finding.line)
        if cand.finding.start_line is not None:
            for line_num in range(cand.finding.start_line, cand.finding.line + 1):
                s.add(line_num)
        for ref in cand.finding.evidence_refs:
            for f in files:
                if file_block_id(f.path) == ref.block_id:
                    ref_set = protected_lines.setdefault(f.path, set())
                    for line_num in range(ref.start_line, ref.end_line + 1):
                        ref_set.add(line_num)
    return protected_lines


def _cited_ids(candidates: tuple[CandidateFindingItem, ...]) -> set[str]:
    """The block ids the candidates cite as evidence."""
    return {ref.block_id for cand in candidates for ref in cand.finding.evidence_refs}


def _cited_excerpts(
    blocks: tuple[ContextBlock, ...], candidates: tuple[CandidateFindingItem, ...]
) -> tuple[ContextBlock, ...]:
    """The L2-L4 blocks a candidate cites as evidence, in payload order (CVS §7.1)."""
    cited = _cited_ids(candidates)
    return tuple(block for block in blocks if block.block_id in cited)


def _cited_retrieved(
    blocks: tuple[RetrievedBlock, ...], candidates: tuple[CandidateFindingItem, ...]
) -> tuple[RetrievedBlock, ...]:
    """The RAG blocks a candidate cites, each place with the definitions it read (CVS §3.5),
    in payload order: the verifier is shown again what the review was (ADR 0001 §9)."""
    cited = _cited_ids(candidates)
    cited_blocks = tuple(block for block in blocks if block.block_id in cited)
    read = definitions_read_by(blocks, cited_blocks)
    return tuple(block for block in blocks if block in cited_blocks or block in read)


# Whether a choice of diff files, cited excerpts and cited RAG blocks fits the verifier prompt.
type _CodeFits = Callable[
    [tuple[ChangedFile, ...], tuple[ContextBlock, ...], tuple[RetrievedBlock, ...]], bool
]


def _with_lines(file: ChangedFile, indices: tuple[int, ...]) -> ChangedFile:
    """``file`` showing only the lines at ``indices``; the file itself when it shows them all."""
    if len(indices) == len(file.lines):
        return file
    return ChangedFile(
        file.path,
        file.status,
        tuple(file.lines[i] for i in indices),
        total_lines=file.total_lines or len(file.lines),
    )


def _fit_verifier_code(
    files: tuple[ChangedFile, ...],
    excerpts: tuple[ContextBlock, ...],
    rules: tuple[ReviewRule, ...],
    candidates: tuple[CandidateFindingItem, ...],
    fits: _CodeFits,
    *,
    retrieved: tuple[RetrievedBlock, ...] = (),
) -> tuple[tuple[ChangedFile, ...], tuple[ContextBlock, ...], tuple[RetrievedBlock, ...]]:
    """The diff lines, the cited excerpts and the cited RAG blocks the verifier is shown.

    Fit order, decided by the tech lead on 2026-10-25 (CVS §7.1): the own diff lines of
    every candidate, across all files; then the cited excerpts, each whole or not at all,
    in payload order; then the other diff lines, file by file. A candidate whose excerpt
    is left out gets ``insufficient_context`` from the verifier. Among the excerpts, as the
    review fit keeps them (CVS §4.1): L4 first, as the payload has it, then each RAG place
    with the definitions it read (CVS §3.5), then each definition a candidate cites on its
    own, then L2 and L3.
    """
    if fits(files, excerpts, retrieved):
        return files, excerpts, retrieved
    protected = _protected_lines(files, candidates)
    order = sorted(
        range(len(files)),
        key=lambda idx: (
            bool(protected.get(files[idx].path)),
            file_priority(files[idx], rules),
            files[idx].path,
        ),
        reverse=True,
    )
    # The shown line indices of each kept file, and the shown excerpts and RAG blocks.
    kept: dict[int, tuple[int, ...]] = {}
    shown: tuple[ContextBlock, ...] = ()
    shown_retrieved: tuple[RetrievedBlock, ...] = ()

    def chosen(index: int | None = None, indices: tuple[int, ...] = ()) -> tuple[ChangedFile, ...]:
        picks = kept if index is None else {**kept, index: indices}
        return tuple(_with_lines(files[i], picks[i]) for i in sorted(picks))

    def widest(index: int, base: tuple[int, ...], extra: tuple[int, ...]) -> tuple[int, ...]:
        """``base`` and the longest prefix of ``extra`` that fits, in file order."""
        best = 0
        if extra and fits(chosen(index, tuple(sorted((*base, *extra)))), shown, shown_retrieved):
            best = len(extra)
        else:
            low, high = 1, len(extra) - 1
            while low <= high:
                mid = (low + high) // 2
                if fits(
                    chosen(index, tuple(sorted((*base, *extra[:mid])))), shown, shown_retrieved
                ):
                    best, low = mid, mid + 1
                else:
                    high = mid - 1
        return tuple(sorted((*base, *extra[:best])))

    # 1. The candidates' own lines, in every file, before anything else.
    for index in order:
        own_numbers = protected.get(files[index].path, set())
        own = tuple(i for i, line in enumerate(files[index].lines) if line.number in own_numbers)
        if picked := widest(index, (), own):
            kept[index] = picked

    # 2. The cited excerpts next to them: L4, then each RAG place with the definitions it
    #    read (one shown already costs nothing), then each cited definition on its own (its
    #    place may have been left out), then L2 and L3. One that does not fit leaves room
    #    for the next; what is shown keeps the payload order.
    cited = _cited_ids(candidates)
    read = definitions_read_by(retrieved, retrieved)
    takes: list[tuple[tuple[ContextBlock, ...], tuple[RetrievedBlock, ...]]] = [
        *(((block,), ()) for block in excerpts if block.level.value == "L4"),
        *(
            ((), (place, *definitions_read_by(retrieved, (place,))))
            for place in retrieved
            if place not in read
        ),
        *(((), (block,)) for block in read if block.block_id in cited),
        *(((block,), ()) for block in excerpts if block.level.value != "L4"),
    ]
    for more, more_retrieved in takes:
        picks = tuple(block for block in excerpts if block in shown or block in more)
        picks_retrieved = tuple(
            block for block in retrieved if block in shown_retrieved or block in more_retrieved
        )
        if fits(chosen(), picks, picks_retrieved):
            shown, shown_retrieved = picks, picks_retrieved

    # 3. The other lines: own lines step 1 had no room for first, then the rest in file order.
    for index in order:
        lines = files[index].lines
        own_numbers = protected.get(files[index].path, set())
        base = kept.get(index, ())
        taken = set(base)
        left = [i for i in range(len(lines)) if i not in taken]
        extra = (
            *(i for i in left if lines[i].number in own_numbers),
            *(i for i in left if lines[i].number not in own_numbers),
        )
        if picked := widest(index, base, extra):
            kept[index] = picked

    return chosen(), shown, shown_retrieved


def _fit_changed_files_for_verifier(
    files: tuple[ChangedFile, ...],
    rules: tuple[ReviewRule, ...],
    max_tokens: int,
    counter: TokenCounter,
    candidates: tuple[CandidateFindingItem, ...] = (),
) -> tuple[ChangedFile, ...]:
    """The diff part of the fit, against a budget for the ``<code_context>`` block alone.

    Test-only seam: no production code calls it (the builder fits through
    ``_fit_verifier_code``); its cases live in the shared ``tests/test_reflection_pass.py``,
    so it goes once #303 lands.
    """

    def fits(
        chosen: tuple[ChangedFile, ...],
        shown: tuple[ContextBlock, ...],
        _retrieved: tuple[RetrievedBlock, ...],
    ) -> bool:
        return counter.count(_verifier_code_context(chosen, shown)) <= max_tokens

    fitted, _, _ = _fit_verifier_code(files, (), rules, candidates, fits)
    return fitted


_UNSUPPORTED_SNAPSHOT_VERIFIER_VERSIONS = frozenset({"v1"})


def _load_verifier_prompt(verifier_version: str) -> tuple[str, str]:
    """Load the verifier prompt asset and reject versions incompatible with the v2 envelope."""
    if verifier_version in _UNSUPPORTED_SNAPSHOT_VERIFIER_VERSIONS:
        raise PolicyError(
            PolicyErrorCode.SNAPSHOT_INTEGRITY_ERROR,
            f"Verifier prompt version {verifier_version!r} is incompatible with the "
            "v2 verifier envelope (RULES_FORMAT_SPEC §8)",
        )
    filename = f"review.verifier.{verifier_version}.md"
    try:
        raw = files("review.prompts").joinpath(filename).read_text(encoding="utf-8")
    except (FileNotFoundError, ModuleNotFoundError, OSError) as exc:
        raise PolicyError(
            PolicyErrorCode.SNAPSHOT_INTEGRITY_ERROR,
            f"Unable to read verifier prompt resource '{filename}': {exc}",
        ) from exc
    if raw.startswith("---"):
        parts = raw.split("---", 2)
        system_prompt = parts[2].strip() if len(parts) >= 3 else raw
    else:
        system_prompt = raw
    return raw, system_prompt


def verify_verifier_mandatory_budget(
    context: ReviewContext,
    counter: TokenCounter | None = None,
    *,
    max_send_budget: int | None = None,
) -> None:
    """Ensure verifier mandatory blocks (system, rules, agents, defaults, conventions) fit budget.

    CVS §4.1 :493-495: "Обязательные system/defaults/policy должны вмещаться также в verifier
    и разрешённый fallback; иначе явная policy_prompt_budget_exceeded до первого вызова."
    """
    if context.policy_snapshot is None:
        return
    profile = context.policy_snapshot.execution_profile
    validate_execution_profile_versions(profile)
    budget = send_budget_for(profile, stage="verification", model_max_prompt_tokens=max_send_budget)

    builder = PromptBuilder()
    mandatory_blocks: list[str] = []
    rules_part = builder.render_policy_rules(context.policy_snapshot)
    agents_part = builder.render_policy_agents(context.policy_snapshot)
    mandatory_blocks.extend([rules_part, agents_part])
    if context.rules:
        mandatory_blocks.append(
            builder.render_service_defaults(
                context.rules,
                defaults_checksum=context.policy_snapshot.defaults_checksum,
            )
        )
    if context.conventions and (
        context.conventions.key_patterns or context.conventions.recommendations
    ):
        mandatory_blocks.append(builder.render_conventions(context.conventions))

    bindings = context.policy_snapshot.prompt_bindings
    version = bindings.verifier_version or "v2"
    _, system_prompt = _load_verifier_prompt(version)

    if counter is None:
        counter_version = profile.counter_version
        counter = token_counter_for(counter_version)

    mandatory_text = system_prompt + "\n".join(mandatory_blocks)
    mandatory_tokens = counter.count(mandatory_text)

    if mandatory_tokens > budget:
        raise PolicyError(
            PolicyErrorCode.PROMPT_BUDGET_EXCEEDED,
            f"Verifier mandatory prompt is {mandatory_tokens} tokens, limit is {budget}",
            limit=budget,
            actual=mandatory_tokens,
        )


class VerifierPromptBuilder:
    """Constructs the prompt and CallManifest for the Reflection Pass verifier."""

    def __init__(self, system_prompt: str | None = None, *, verifier_version: str = "v2") -> None:
        self._verifier_version = verifier_version
        if system_prompt is not None:
            self._system_prompt = system_prompt
            self._raw_prompt = system_prompt
        else:
            self._raw_prompt, self._system_prompt = _load_verifier_prompt(verifier_version)

    def build_verifier_prompt(
        self,
        *,
        candidates: tuple[CandidateFindingItem, ...],
        context: ReviewContext,
        call_id: uuid.UUID | None = None,
        max_prompt_tokens: int | None = None,
    ) -> tuple[VerifierPrompt, CallManifest]:
        """The verifier prompt and its manifest; ``max_prompt_tokens`` is the route window."""
        call_id = call_id or uuid.uuid4()
        self._ensure_bound_verifier_prompt(context)
        builder = PromptBuilder()
        snapshot = context.policy_snapshot
        counter = token_counter_for(
            snapshot.execution_profile.counter_version if snapshot is not None else None
        )
        # The snapshot path counts every manifest block with the pinned counter (R19).
        manifest_counter = counter if snapshot is not None else None
        mandatory_blocks, conventions_rendered = _verifier_mandatory_blocks(builder, context)
        candidate_blocks, cand_xml_list = _candidate_manifest_blocks(candidates, manifest_counter)
        candidates_xml = _candidates_xml(cand_xml_list)
        mandatory_blocks.append(candidates_xml)
        fitted = self._fit_verifier_code_context(
            context,
            candidates,
            mandatory_blocks,
            max_prompt_tokens=max_prompt_tokens,
            counter=counter,
        )
        return self._assemble_verifier_result(
            builder,
            context,
            candidates,
            fitted,
            prefix=mandatory_blocks[:-1],
            call_id=call_id,
            manifest_counter=manifest_counter,
            conventions_rendered=conventions_rendered,
            candidate_blocks=candidate_blocks,
        )

    def _assemble_verifier_result(
        self,
        builder: PromptBuilder,
        context: ReviewContext,
        candidates: tuple[CandidateFindingItem, ...],
        fitted: tuple[
            tuple[ChangedFile, ...], tuple[ContextBlock, ...], tuple[RetrievedBlock, ...]
        ],
        *,
        prefix: list[str],
        call_id: uuid.UUID,
        manifest_counter: TokenCounter | None,
        conventions_rendered: str | None,
        candidate_blocks: list[ManifestBlock],
    ) -> tuple[VerifierPrompt, CallManifest]:
        fitted_files, shown_excerpts, shown_retrieved = fitted
        sent_ranges = _shown_ranges(fitted_files, shown_excerpts, shown_retrieved)
        sent_parts = [_candidate_xml(cand, shown_ranges=sent_ranges) for cand in candidates]
        if manifest_counter is not None:
            candidate_blocks = [
                replace(block, tokens=manifest_counter.count(part))
                for block, part in zip(candidate_blocks, sent_parts, strict=True)
            ]
        user = _verifier_user_message(
            prefix, fitted_files, shown_excerpts, shown_retrieved, _candidates_xml(sent_parts)
        )
        prompt = VerifierPrompt(system=self._system_prompt, user=user)
        fitted_context = replace(
            context,
            changed_files=fitted_files,
            context_blocks=shown_excerpts,
            retrieved=shown_retrieved,
        )
        manifest = _build_verifier_manifest(
            builder,
            fitted_context,
            call_id=call_id,
            manifest_counter=manifest_counter,
            conventions_rendered=conventions_rendered,
            candidate_blocks=candidate_blocks,
        )
        return prompt, manifest

    def _ensure_bound_verifier_prompt(self, context: ReviewContext) -> None:
        if context.policy_snapshot is None:
            return
        bindings = context.policy_snapshot.prompt_bindings
        bound_version = bindings.verifier_version
        if bound_version and (
            bound_version != self._verifier_version
            or bound_version in _UNSUPPORTED_SNAPSHOT_VERIFIER_VERSIONS
        ):
            self._raw_prompt, self._system_prompt = _load_verifier_prompt(bound_version)
            self._verifier_version = bound_version
        expected_checksum = bindings.verifier_checksum
        actual_checksum = sha256(self._raw_prompt.encode("utf-8")).hexdigest()
        if not expected_checksum or actual_checksum != expected_checksum:
            raise PolicyError(
                PolicyErrorCode.SNAPSHOT_INTEGRITY_ERROR,
                f"Verifier prompt checksum mismatch: expected {expected_checksum!r}, "
                f"got {actual_checksum!r}",
            )

    def _fit_verifier_code_context(
        self,
        context: ReviewContext,
        candidates: tuple[CandidateFindingItem, ...],
        mandatory_blocks: list[str],
        *,
        max_prompt_tokens: int | None,
        counter: TokenCounter,
    ) -> tuple[tuple[ChangedFile, ...], tuple[ContextBlock, ...], tuple[RetrievedBlock, ...]]:
        shown_excerpts = _cited_excerpts(context.context_blocks, candidates)
        # The RAG blocks follow the prompt's retrieved section, as the manifest lists them.
        shown_retrieved = (
            _cited_retrieved(context.retrieved, candidates) if context.retrieved_section else ()
        )
        if context.policy_snapshot is None:
            return context.changed_files, shown_excerpts, shown_retrieved
        # Context fitting per CVS §7.1 (:782): reserve room for IDs, candidates, and policy docs
        max_send_budget = send_budget_for(
            context.policy_snapshot.execution_profile,
            stage="verification",
            model_max_prompt_tokens=max_prompt_tokens,
        )
        _check_verifier_floor(
            self._system_prompt, mandatory_blocks, max_send_budget, counter, candidates
        )
        system_tokens = counter.count(self._system_prompt)
        prefix = mandatory_blocks[:-1]
        return _fit_verifier_code(
            context.changed_files,
            shown_excerpts,
            context.rules,
            candidates,
            lambda files, excerpts, retrieved: (
                _verifier_prompt_tokens(
                    system_tokens,
                    prefix,
                    candidates,
                    counter,
                    files=files,
                    excerpts=excerpts,
                    retrieved=retrieved,
                )
                <= max_send_budget
            ),
            retrieved=shown_retrieved,
        )

    # Pre-send guard on verifier prompt tokens is performed in ReflectionPass.verify.


def _verifier_prompt_tokens(
    system_tokens: int,
    prefix: list[str],
    candidates: tuple[CandidateFindingItem, ...],
    counter: TokenCounter,
    *,
    files: tuple[ChangedFile, ...],
    excerpts: tuple[ContextBlock, ...],
    retrieved: tuple[RetrievedBlock, ...],
) -> int:
    # CONTRACT: the same sum as the pre-send guard in ReflectionPass.verify_recorded.
    shown = _shown_ranges(files, excerpts, retrieved)
    parts = [_candidate_xml(cand, shown_ranges=shown) for cand in candidates]
    msg = _verifier_user_message(prefix, files, excerpts, retrieved, _candidates_xml(parts))
    return system_tokens + counter.count(msg)


def _check_verifier_floor(
    system_prompt: str,
    mandatory_blocks: list[str],
    max_send_budget: int,
    counter: TokenCounter,
    candidates: tuple[CandidateFindingItem, ...],
) -> None:
    mandatory_tokens = counter.count(system_prompt + "\n".join(mandatory_blocks))
    if mandatory_tokens > max_send_budget:
        raise RunFailure(
            "verification_context_overflow",
            f"Verifier mandatory prompt is {mandatory_tokens} tokens, limit is {max_send_budget}",
        )
    empty_tokens = _verifier_prompt_tokens(
        counter.count(system_prompt),
        mandatory_blocks[:-1],
        candidates,
        counter,
        files=(),
        excerpts=(),
        retrieved=(),
    )
    if empty_tokens > max_send_budget:
        raise RunFailure(
            "verification_context_overflow",
            f"Verifier prompt is {empty_tokens} tokens, limit is {max_send_budget}",
        )

    # Pre-send guard on verifier prompt tokens is performed in ReflectionPass.verify.


def _verifier_mandatory_blocks(
    builder: PromptBuilder, context: ReviewContext
) -> tuple[list[str], str | None]:
    mandatory_blocks: list[str] = []
    if context.policy_snapshot is not None:
        validate_execution_profile_versions(context.policy_snapshot.execution_profile)
        mandatory_blocks.extend(
            [
                builder.render_policy_rules(context.policy_snapshot),
                builder.render_policy_agents(context.policy_snapshot),
            ]
        )
        if context.rules:
            mandatory_blocks.append(
                builder.render_service_defaults(
                    context.rules,
                    defaults_checksum=context.policy_snapshot.defaults_checksum,
                )
            )
    # Low-trust conventions (CVS §7.1 :782)
    conventions_rendered: str | None = None
    if context.conventions and (
        context.conventions.key_patterns or context.conventions.recommendations
    ):
        conventions_rendered = builder.render_conventions(context.conventions)
        mandatory_blocks.append(conventions_rendered)
    return mandatory_blocks, conventions_rendered


def _candidate_manifest_blocks(
    candidates: tuple[CandidateFindingItem, ...], manifest_counter: TokenCounter | None
) -> tuple[list[ManifestBlock], list[str]]:
    # The mandatory floor has no code blocks, so it omits evidence refs like the empty trial.
    cand_xml_list = [_candidate_xml(cand, shown_ranges={}) for cand in candidates]
    candidate_blocks: list[ManifestBlock] = []
    for cand, cand_xml in zip(candidates, cand_xml_list, strict=True):
        finding = cand.finding
        start_l = finding.start_line or finding.line
        candidate_blocks.append(
            ManifestBlock(
                block_id=cand.candidate_id,
                source_role=SourceRole.CANDIDATE,
                source_kind="candidate_findings",
                path=finding.path,
                start_line=start_l,
                end_line=finding.line,
                shown_line_count=1,
                shown_ranges=((start_l, finding.line),),
                tokens=None if manifest_counter is None else manifest_counter.count(cand_xml),
            )
        )
    return candidate_blocks, cand_xml_list


def _verifier_user_message(
    prefix: list[str],
    files: tuple[ChangedFile, ...],
    excerpts: tuple[ContextBlock, ...],
    retrieved: tuple[RetrievedBlock, ...],
    findings_xml: str,
) -> str:
    code = _verifier_code_context(files, excerpts, retrieved)
    return "\n".join([*prefix, code, findings_xml])


def _build_verifier_manifest(
    builder: PromptBuilder,
    fitted_context: ReviewContext,
    *,
    call_id: uuid.UUID,
    manifest_counter: TokenCounter | None,
    conventions_rendered: str | None,
    candidate_blocks: list[ManifestBlock],
) -> CallManifest:
    # The manifest names exactly the shown code: never an uncited or dropped excerpt or RAG block.
    base_manifest = builder.build_manifest(
        fitted_context, call_id=call_id, stage="verification", counter=manifest_counter
    )
    conventions_blocks: list[ManifestBlock] = []
    if conventions_rendered is not None:
        conv_lines = len(conventions_rendered.splitlines()) or 1
        conventions_blocks.append(
            ManifestBlock(
                block_id="repo-conventions",
                source_role=SourceRole.CONVENTIONS,
                source_kind="generated_conventions",
                start_line=1,
                end_line=conv_lines,
                shown_line_count=conv_lines,
                shown_ranges=((1, conv_lines),),
                tokens=None
                if manifest_counter is None
                else manifest_counter.count(conventions_rendered),
            )
        )
    return CallManifest(
        call_id=call_id,
        run_id=base_manifest.run_id,
        stage="verification",
        recovery_kind="none",
        blocks=base_manifest.blocks + tuple(conventions_blocks) + tuple(candidate_blocks),
    )


def _service_defaults_check_lines(context: ReviewContext) -> dict[str, int]:
    """The shown stable check_id of each service default -> its line in the defaults block."""
    service_defaults_check_lines: dict[str, int] = {}
    line_offset = 1
    if context.rules:
        defaults_checksum = (
            context.policy_snapshot.defaults_checksum
            if context.policy_snapshot is not None
            else None
        )
        for r in context.rules:
            check_ids = get_rule_check_ids(r, defaults_checksum=defaults_checksum)
            for c_id in check_ids:
                if c_id in service_defaults_check_lines:
                    raise PolicyError(
                        PolicyErrorCode.SNAPSHOT_INTEGRITY_ERROR,
                        f"Duplicate service defaults check ID {c_id!r}",
                    )
                service_defaults_check_lines[c_id] = line_offset
                line_offset += 1
    return service_defaults_check_lines


def verification_answer_errors(
    output: VerificationOutput,
    *,
    candidates: tuple[CandidateFindingItem, ...],
    manifest: CallManifest,
    context: ReviewContext,
    check_lines: Mapping[str, int],
) -> list[str]:
    """The errors of a schema-valid verifier answer against its call's manifest (CVS §7.2).

    Empty when the answer is acceptable: one decision per candidate ID, every ref shown in
    ``manifest`` with its source role and revision, and a requirement of its rule for each
    supported rule finding (RULES_FORMAT_SPEC §8.2). An uncited contradicted rule finding is
    downgraded to ``insufficient_context`` after validation (#691). The gateway validator
    sends them to the bounded repair and the fallback; ``ReflectionPass`` raises the first as
    its final guard. At most ``_MAX_ANSWER_ERRORS``, carrying only counts, line numbers, our
    candidate ids, the candidate's ``rule_name`` (or its service-defaults rule id) with the
    policy block it needs, manifest source roles and block revisions, the PR's ``diff_old_sha``,
    and block, check and candidate ids cut to 64 characters, model text only when such an id
    matched nothing in the manifest or the candidates; never ``reason`` or other answer text.
    ``check_lines`` is ``_service_defaults_check_lines(context)``.
    """
    # Ensure exact 1:1 match of decisions to candidate IDs
    cand_by_id = {c.candidate_id: c for c in candidates}
    decision_ids = {d.candidate_id for d in output.decisions}
    if len(output.decisions) != len(candidates) or decision_ids != set(cand_by_id.keys()):
        return [
            f"Verifier returned decisions for {len(output.decisions)} items, "
            f"expected {len(candidates)}{_candidate_mismatch(output, cand_by_id)}"
        ]

    errors: list[str] = []
    for decision in output.decisions:
        cand = cand_by_id[decision.candidate_id]
        cand_id_clean = decision.candidate_id[:64]
        # 1. Validate evidence_refs
        for ref in decision.evidence_refs:
            error = _evidence_ref_error(ref, cand_id_clean, manifest, context)
            if error is not None:
                errors.append(error)
        # 2. Validate requirement_refs
        for req_ref in decision.requirement_refs:
            error = _requirement_ref_error(req_ref, cand, cand_id_clean, manifest, check_lines)
            if error is not None:
                errors.append(error)
        # 3. For supported with rule_name, require at least one matching requirement_ref
        # (RULES_FORMAT_SPEC §8.2); uncited contradicted is downgraded after validation (#691).
        error = _rule_requirement_error(decision, cand, manifest)
        if error is not None:
            errors.append(error)
    return errors[:_MAX_ANSWER_ERRORS]


def _candidate_mismatch(
    output: VerificationOutput, cand_by_id: Mapping[str, CandidateFindingItem]
) -> str:
    """What breaks the 1:1 match, for the repair: ``": missing …; unknown …; duplicated …"``.

    Missing and duplicated ids are ours; unknown ids are the model's, cut to 64 characters, at
    most ``_MAX_UNKNOWN_IDS`` named and the rest counted. Each group sorted, empty ones left out.
    """
    counts = Counter(d.candidate_id for d in output.decisions)
    missing = sorted(c_id for c_id in cand_by_id if c_id not in counts)
    unknown = sorted({c_id[:64] for c_id in counts if c_id not in cand_by_id})
    duplicated = sorted(c_id for c_id in cand_by_id if counts[c_id] > 1)
    groups: list[str] = []
    if missing:
        groups.append(f"missing {', '.join(missing)}")
    if unknown:
        more = len(unknown) - _MAX_UNKNOWN_IDS
        suffix = f" (+{more} more)" if more > 0 else ""
        groups.append(f"unknown {', '.join(unknown[:_MAX_UNKNOWN_IDS])}{suffix}")
    if duplicated:
        groups.append(f"duplicated {', '.join(duplicated)}")
    return f": {'; '.join(groups)}" if groups else ""


def _evidence_ref_error(
    ref: EvidenceRef, cand_id_clean: str, manifest: CallManifest, context: ReviewContext
) -> str | None:
    block_id_clean = ref.block_id[:64]
    block = manifest.get_block(ref.block_id)
    if block is None:
        return f"Decision {cand_id_clean} evidence_ref {block_id_clean} not found in manifest"
    if block.source_role not in {
        "diff",
        "source_excerpt",
        "ast_excerpt",
        "retrieved_excerpt",
    }:
        return (
            f"Decision {cand_id_clean} evidence_ref {block_id_clean} "
            f"has non-code role '{block.source_role}'"
        )
    if block.revision is not None and context.pr_meta is not None:
        if block.side == "LEFT":
            expected_rev = context.pr_meta.diff_old_sha
            if not expected_rev or block.revision != expected_rev:
                return (
                    f"Decision {cand_id_clean} evidence_ref {block_id_clean} "
                    f"LEFT revision '{block.revision}' does not match "
                    f"PR diff_old_sha '{expected_rev}'"
                )
        else:
            expected_rev = context.pr_meta.head_sha
            # Fail closed like LEFT (D7, #144): without a head no revision passes.
            if not expected_rev or block.revision != expected_rev:
                return (
                    f"Decision {cand_id_clean} evidence_ref {block_id_clean} "
                    f"revision '{block.revision}' does not match PR revision"
                )
    if not manifest.is_range_shown(ref.block_id, ref.start_line, ref.end_line):
        return (
            f"Decision {cand_id_clean} evidence_ref {block_id_clean}:"
            f"{ref.start_line}-{ref.end_line} is not shown in verifier manifest"
        )
    return None


def _requirement_ref_error(
    req_ref: RequirementRef,
    cand: CandidateFindingItem,
    cand_id_clean: str,
    manifest: CallManifest,
    check_lines: Mapping[str, int],
) -> str | None:
    req_block_id_clean = req_ref.block_id[:64]
    block = manifest.get_block(req_ref.block_id)
    if block is None:
        return (
            f"Decision {cand_id_clean} requirement_ref block "
            f"'{req_block_id_clean}' not found in manifest"
        )
    if block.source_role not in {"policy_document", "service_defaults"}:
        return (
            f"Decision {cand_id_clean} requirement_ref block "
            f"'{req_block_id_clean}' has invalid role '{block.source_role}'"
        )
    if not manifest.is_range_shown(req_ref.block_id, req_ref.start_line, req_ref.end_line):
        return (
            f"Decision {cand_id_clean} requirement_ref range "
            f"{req_ref.start_line}-{req_ref.end_line} "
            f"not shown in '{req_block_id_clean}'"
        )
    if block.source_role != "service_defaults":
        if req_ref.check_id is not None:
            return (
                f"Decision {cand_id_clean} check_id is only allowed "
                f"for service_defaults, got '{block.source_role}'"
            )
        return None
    if req_ref.check_id is None:
        return f"Decision {cand_id_clean} check_id is required for service_defaults"
    req_check_id_clean = req_ref.check_id[:64]
    # Any existing check may stand beside the attributed one (CVS §7.2); that the attributed
    # one is cited is a question to the whole decision, ``_rule_requirement_error``.
    expected_line = check_lines.get(req_ref.check_id)
    if expected_line is None:
        rule_id = _attributed_check_id(cand.finding.rule_name)
        target = "any service defaults rule"
        if rule_id is not None:
            target = f"service defaults rule '{rule_id}'"
        return f"Decision {cand_id_clean} check_id '{req_check_id_clean}' does not match {target}"
    if not (req_ref.start_line <= expected_line <= req_ref.end_line):
        return (
            f"Decision {cand_id_clean} requirement_ref range "
            f"{req_ref.start_line}-{req_ref.end_line} does not cover check "
            f"'{req_check_id_clean}' line {expected_line}"
        )
    return None


def _cites_attributed_requirement(
    req_ref: RequirementRef, rule_name: str, manifest: CallManifest
) -> bool:
    """Whether the ref leads to the requirement ``rule_name`` names: its document or its check."""
    block = manifest.get_block(req_ref.block_id)
    if block is None:
        return False
    check_id = _attributed_check_id(rule_name)
    if check_id is not None:
        return block.source_role == "service_defaults" and req_ref.check_id == check_id
    source = _POLICY_SOURCES.get(rule_name)
    return source is not None and block.source_kind == source[1]


def _rule_requirement_error(
    decision: VerificationDecision, cand: CandidateFindingItem, manifest: CallManifest
) -> str | None:
    rname = cand.finding.rule_name
    if rname is None or decision.status != "supported":
        return None
    refs = decision.requirement_refs
    if any(_cites_attributed_requirement(ref, rname, manifest) for ref in refs):
        return None
    required = " ".join(f"{key} '{value}'" for key, value in _attributed_requirement(rname).items())
    remedy = f": cite {required}, or answer 'insufficient_context'" if required else ""
    rule_id = _attributed_check_id(rname)
    other_check_id = next((ref.check_id for ref in refs if ref.check_id is not None), None)
    if rule_id is not None and other_check_id is not None:
        return (
            f"Decision {decision.candidate_id[:64]} check_id '{other_check_id[:64]}' "
            f"does not match service defaults rule '{rule_id}'{remedy}"
        )
    return (
        f"Decision {decision.candidate_id} for candidate with rule_name '{rname}' "
        f"requires at least one matching requirement_ref for this rule{remedy}"
    )


def _downgrade_uncited_contradictions(
    *,
    decisions: Sequence[VerificationDecision],
    candidates: tuple[CandidateFindingItem, ...],
    manifest: CallManifest,
) -> tuple[VerificationDecision, ...]:
    """Downgrade contradicted rule findings lacking a matching requirement_ref (#691)."""
    cand_by_id = {c.candidate_id: c for c in candidates}
    updated: list[VerificationDecision] = []
    for decision in decisions:
        cand = cand_by_id.get(decision.candidate_id)
        rname = cand.finding.rule_name if cand is not None else None
        if (
            decision.status == "contradicted"
            and rname is not None
            and not any(
                _cites_attributed_requirement(ref, rname, manifest)
                for ref in decision.requirement_refs
            )
        ):
            _LOGGER.info(
                "Verifier downgraded uncited contradicted decision %s to insufficient_context",
                decision.candidate_id[:64],
                extra={"candidate_id": decision.candidate_id[:64], "rule_name": rname},
            )
            decision = decision.model_copy(update={"status": "insufficient_context"})
        updated.append(decision)
    return tuple(updated)


def _build_verification_record(
    *,
    parsed: VerificationOutput,
    candidates: tuple[CandidateFindingItem, ...],
    answered_manifest: CallManifest,
    accepted_call_id: uuid.UUID | None,
    manifest_id: uuid.UUID | None,
) -> VerificationRecord:
    decisions = _downgrade_uncited_contradictions(
        decisions=parsed.decisions,
        candidates=candidates,
        manifest=answered_manifest,
    )
    return VerificationRecord(
        decisions=decisions,
        candidate_ids=tuple(c.candidate_id for c in candidates),
        accepted_call_id=accepted_call_id,
        manifest_id=manifest_id,
        rule_line_refs={
            decision.candidate_id: ref
            for decision in decisions
            if (ref := _rule_line_ref(decision, answered_manifest)) is not None
        },
    )


def _rule_line_ref(decision: VerificationDecision, manifest: CallManifest) -> RuleLineRef | None:
    """The first requirement in the rules document; a decision may also cite other sources.

    The manifest gives the revision (RULES_FORMAT_SPEC §8.2); the answer check has already
    proved the range is shown, and a policy block numbers the lines of its file.
    """
    for req_ref in decision.requirement_refs:
        block = manifest.get_block(req_ref.block_id)
        if (
            block is not None
            and block.source_kind == "repository_rules"
            and block.path == RULES_DOCUMENT_PATH
            and block.revision is not None
        ):
            return RuleLineRef(block.revision, req_ref.start_line, req_ref.end_line)
    return None


class ReflectionPass:
    """Orchestrates candidate verification against visible code and policy requirements."""

    def __init__(
        self,
        model: VerifierModel,
        *,
        system_prompt: str | None = None,
    ) -> None:
        self._model = model
        self._system_prompt = system_prompt

    @cached_property
    def _prompt_builder(self) -> VerifierPromptBuilder:
        """Built when the pass first verifies: the worker gives every attempt a pass, a legacy
        one too, which never verifies, so a missing verifier prompt file must not fail it."""
        return VerifierPromptBuilder(system_prompt=self._system_prompt)

    def max_prompt_tokens(self) -> int | None:
        """The verifier route's prompt window, when the model knows it (R10)."""
        return self._model.max_prompt_tokens() if isinstance(self._model, VerifierWindow) else None

    async def verify(
        self,
        *,
        candidates: tuple[CandidateFindingItem, ...],
        context: ReviewContext,
    ) -> tuple[VerificationDecision, ...]:
        record = await self.verify_recorded(candidates=candidates, context=context)
        return record.decisions

    async def verify_recorded(
        self,
        *,
        candidates: tuple[CandidateFindingItem, ...],
        context: ReviewContext,
    ) -> VerificationRecord:
        """``verify`` plus what the ``llm.verify`` run action records (R13)."""
        if not candidates:
            return VerificationRecord(decisions=(), candidate_ids=())

        window = self.max_prompt_tokens()
        prompt, manifest = await asyncio.to_thread(
            self._prompt_builder.build_verifier_prompt,
            candidates=candidates,
            context=context,
            max_prompt_tokens=window,
        )

        # Pre-send guard on verifier prompt tokens
        if context.policy_snapshot is not None:
            profile = context.policy_snapshot.execution_profile
            counter = token_counter_for(profile.counter_version)
            total_tokens = counter.count(prompt.system) + counter.count(prompt.user)
            max_send_budget = send_budget_for(
                profile, stage="verification", model_max_prompt_tokens=window
            )
            if total_tokens > max_send_budget:
                raise RunFailure(
                    "verification_context_overflow",
                    f"Verifier prompt is {total_tokens} tokens, limit is {max_send_budget}",
                )
            verify_provenance_pre_send_guard(
                manifest, context=context, snapshot=context.policy_snapshot
            )

        check_lines = _service_defaults_check_lines(context)

        def check(output: VerificationOutput, call_manifest: CallManifest) -> list[str]:
            return verification_answer_errors(
                output,
                candidates=candidates,
                manifest=call_manifest,
                context=context,
                check_lines=check_lines,
            )

        try:
            reply = await self._model.verify(
                system_prompt=prompt.system,
                user_prompt=prompt.user,
                manifest=manifest,
                context=context,
                check=check,
            )
        except TimeoutError as exc:
            raise VerificationUnavailableError("Verifier model timed out") from exc
        except (
            VerificationInvalidOutputError,
            VerificationUnavailableError,
            PolicyError,
        ):
            raise
        except Exception as exc:
            error_code = getattr(exc, "error_code", None)
            if error_code in {"llm_invalid_output", "verification_invalid_output"}:
                raise VerificationInvalidOutputError("Verifier model output invalid") from exc
            if error_code in {"llm_timeout", "llm_unavailable", "verification_unavailable"}:
                raise VerificationUnavailableError("Verifier model unavailable") from exc
            if error_code in {"budget_exceeded", "verification_budget_exceeded"}:
                raise RunFailure(
                    "verification_budget_exceeded", "Verifier budget exceeded"
                ) from exc
            if error_code in {"deadline_exceeded", "verification_deadline_exceeded"}:
                raise RunFailure(
                    "verification_deadline_exceeded", "Verifier deadline exceeded"
                ) from exc
            if error_code in {"llm_context_overflow", "verification_context_overflow"}:
                raise RunFailure(
                    "verification_context_overflow", "Verifier prompt context overflow"
                ) from exc
            if error_code == "llm_payment_required":
                # PIPELINE_SPEC §6: a 402 is not retried by the run either.
                raise RunFailure(
                    "llm_payment_required", "Verifier provider payment required"
                ) from exc
            if error_code == "llm_rate_limited":
                # RetryDelays waits at least this retry_after (2m at least, the 10m queue
                # above two minutes, up to one day); the cap keeps a huge provider header
                # from overflowing timedelta.
                retry_after_s = getattr(exc, "retry_after_s", None) or 0
                raise RunFailure(
                    "verification_unavailable",
                    "Verifier model rate limited",
                    retry_after=timedelta(seconds=min(retry_after_s, _MAX_RETRY_AFTER_S)),
                ) from exc
            if isinstance(exc, (RunFailure, RunCancelled)):
                # Not a provider error: a manifest write that failed keeps internal_error
                # (PIPELINE_SPEC:174) and a cancellation stays a cancellation.
                raise
            raise VerificationUnavailableError("Verifier model call failed") from exc

        manifest_id: uuid.UUID | None = None
        accepted_manifest: CallManifest | None = None
        if isinstance(reply, VerifierReply):
            raw_output, accepted_call_id = reply.output, reply.accepted_call_id
            manifest_id, accepted_manifest = reply.manifest_id, reply.accepted_manifest
        else:
            raw_output, accepted_call_id = reply, None
        try:
            if isinstance(raw_output, (str, bytes)):
                parsed = VerificationOutput.model_validate_json(raw_output)
            elif isinstance(raw_output, Mapping):
                parsed = VerificationOutput.model_validate(dict(raw_output))
            else:
                raise VerificationInvalidOutputError(
                    f"Unexpected verifier output type: {type(raw_output)}"
                )
        except VerificationInvalidOutputError:
            raise
        except (ValidationError, ValueError, json.JSONDecodeError) as exc:
            raise VerificationInvalidOutputError(
                "Malformed verifier response schema or JSON"
            ) from exc

        # The final guard: the same checks the gateway validator ran on the accepted answer,
        # against that call's manifest (CVS §7.2), the base one when the model names none.
        answered_manifest = manifest if accepted_manifest is None else accepted_manifest
        errors = verification_answer_errors(
            parsed,
            candidates=candidates,
            manifest=answered_manifest,
            context=context,
            check_lines=check_lines,
        )
        if errors:
            raise VerificationInvalidOutputError(errors[0])

        return _build_verification_record(
            parsed=parsed,
            candidates=candidates,
            answered_manifest=answered_manifest,
            accepted_call_id=accepted_call_id,
            manifest_id=manifest_id,
        )


def filter_verified_candidates(
    *,
    candidates: tuple[CandidateFindingItem, ...],
    decisions: tuple[VerificationDecision, ...],
    context: ReviewContext | None = None,
    claim_syntax: ClaimSyntaxInspector | None = None,
) -> tuple[list[CandidateFindingItem], list[tuple[CandidateFindingItem, VerificationStatus, str]]]:
    """Filter candidates, returning only supported ones for publication.

    Evaluates candidates in two stages:
    1. Verifier LLM decisions (Pass 5).
    2. Deterministic claim auditing against full source context (issue #445):
       - missing-import claims against parsed runtime imports (TS/JS/Python),
       - missing try/catch claims against AST try body containment,
       - cross-file comparative claims against cited external evidence blocks.

    Candidates failing either stage are rejected with their status and audit reason.
    """
    decision_map = {d.candidate_id: d for d in decisions}
    context_blocks = collect_context_blocks(context) if context is not None else None
    source_cache: dict[str, bytes | None] = {}
    supported: list[CandidateFindingItem] = []
    rejected: list[tuple[CandidateFindingItem, VerificationStatus, str]] = []

    for cand in candidates:
        dec = decision_map.get(cand.candidate_id)
        if dec is not None and dec.status == "supported":
            source_bytes: bytes | None = None
            if context is not None:
                path = cand.finding.path
                if path not in source_cache:
                    source_cache[path] = extract_full_source_bytes(context, path)
                source_bytes = source_cache[path]

            audit = audit_candidate_claim(
                cand.finding,
                source_bytes,
                claim_syntax=claim_syntax,
                context_blocks=context_blocks,
            )
            if audit.status != "supported":
                rejected.append(
                    (cand, audit.status, audit.reason or "Candidate claim contradicted")
                )
            else:
                supported.append(cand)
        else:
            status = dec.status if dec is not None else "insufficient_context"
            reason = dec.reason if dec is not None else "Missing verifier decision"
            rejected.append((cand, status, reason))

    return supported, rejected
