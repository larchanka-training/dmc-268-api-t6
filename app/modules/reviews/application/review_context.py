"""Assemble the review context L1-L4 with provenance (CONTEXT_AND_VERIFICATION_SPEC §3-4),
and with a RAG plan the slot of graph candidates (ADR 0001 §9).

Deterministic code only: no model call. The ignore policy is applied before any file is
chosen or read, and again for every file reached through an import; a cache hit is never
a permission to show a file. Every block names its source lines, so a later check can
tell what a model was really shown.
"""

from __future__ import annotations

import copy
import hashlib
import logging
import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Protocol, Self
from uuid import UUID

from app.modules.code_index.domain.enums import EdgeKind
from app.modules.code_index.domain.rag_index import RagIndex
from app.modules.reviews.application.ast_resolution import (
    MAX_IMPORTED_FILES,
    FileUnavailable,
    ImportRef,
    ImportResolution,
    ImportResolver,
    RevisionTree,
    SymbolRef,
    affected_symbols,
    go_module_path,
)
from app.modules.reviews.application.ast_symbols import (
    AstFacts,
    AstFailureReason,
    AstLanguage,
    SourceParser,
    SymbolKind,
    language_for_path,
)
from app.modules.reviews.application.context_provenance import (
    LineRange,
    SourceRef,
    SourceRole,
    hunk_source_refs,
)
from app.modules.reviews.application.context_sources import (
    checked_source,
    ends_the_run,
    guarded_facts,
)
from app.modules.reviews.application.diff_map import (
    DiffFile,
    DiffHunk,
    DiffMap,
    DiffSide,
    PatchState,
    RowKind,
    has_reviewable_hunks,
    is_supported_path,
)
from app.modules.reviews.application.get_run_diff import MAX_DIFF_LINES as MAX_DIFF_LINES
from app.modules.reviews.application.graph_retriever import GraphRetriever
from app.modules.reviews.application.policy_errors import PolicyError
from app.modules.reviews.application.policy_snapshot import PolicySnapshot
from app.modules.reviews.application.prompt_budget import (
    TokenCounter,
    _kind_weight,
    _matches_rule,
)
from app.modules.reviews.application.prompt_builder import ReviewRule
from app.modules.reviews.application.rag_context import (
    RAG_CANDIDATE_MISSING,
    RAG_LIMIT,
    CachedBlobSource,
    RagCandidates,
    RetrievedPlace,
    ReverseEdgeSelector,
)
from app.modules.reviews.application.review_ignore import IgnoreMatcher, IgnoreResult
from app.modules.reviews.application.run_failures import (
    RequiredSourceUnavailable,
    RunCancelled,
    RunFailure,
    degraded_budget_error_code,
)
from app.modules.reviews.application.run_trace import REDACTED_STEP_ERROR_MESSAGE

_LOGGER = logging.getLogger(__name__)

WINDOW_LINES = 30
WIDE_WINDOW_LINES = 80
FULL_FILE_MAX_LINES = 1_500
FULL_FILE_MAX_TOKENS = 12_000
FRAGMENT_MAX_LINES = 200
FRAGMENT_MAX_TOKENS = 2_000
AST_CONTEXT_MAX_TOKENS = 8_000
RAG_CONTEXT_MAX_TOKENS = 4_000
MAX_AST_FILES = 50
_ROW_PREFIX = {RowKind.CONTEXT: " ", RowKind.ADDED: "+", RowKind.REMOVED: "-"}
_ENCLOSING_KINDS = frozenset(
    {SymbolKind.FUNCTION, SymbolKind.METHOD, SymbolKind.CLASS, SymbolKind.TYPE}
)


class ContextLevel(StrEnum):
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"
    L4 = "L4"
    RAG = "RAG"


class Representation(StrEnum):
    EXACT_LINES = "exact_lines"
    SIGNATURE = "signature"


class ContextStatus(StrEnum):
    REVIEW = "review"
    SUMMARY_ONLY = "summary_only"
    ALL_CHANGES_IGNORED = "all_changes_ignored"
    NO_CHANGES = "no_changes"
    # No analysable text, no model call: coverage none for technical skips and exclusions
    # only (#130 F5), partial when an incomplete file is among them (no-text partial, #497).
    NO_REVIEWABLE_TEXT = "no_reviewable_text"


class NoReviewableText(Exception):
    """The attempt's change has no text the review could check (CVS §2.2).

    Coverage none (technical skips only, #130 F5) or no-text partial (an incomplete file,
    #497). The context stage of a snapshot-path run raises it after it recorded
    ``context.build`` and the attempt's ``context_payloads`` row; the use case then publishes
    the backend result without any model call. Only ``ExecuteReviewRun`` handles it, around
    ``ReviewRunProcessor.prepare``; elsewhere ``classify_failure`` makes it ``internal_error``.
    """


class SummaryOnlyReview(Exception):
    """The attempt is summary-only and stops before conventions, review, and the verifier.

    The context stage raises it after ``context.build`` (#313). ``ExecuteReviewRun``
    publishes ``NoModelAnswer``, beside ``NoReviewableText``.
    """


@dataclass(frozen=True)
class ContextBlock:
    block_id: str
    level: ContextLevel
    file_id: str | None
    source: SourceRef
    representation: Representation
    text: str
    tokens: int
    truncated: bool
    # The other side of a diff hunk: removed lines come from the old revision.
    related_sources: tuple[SourceRef, ...] = ()


def snapshot_block(block: ContextBlock) -> ContextBlock:
    """``block`` as the snapshot path shows, records and cites it.

    The stage's L4 id embeds the symbol's path (``L4:{revision[:12]}:{path}#{index}``), so
    a long path passes the 128-character limit of a v2 ``EvidenceRef`` and the excerpt
    could not be cited. The snapshot path names it by its revision and a digest of that
    id, unique as the id is; the payload, its ``context.build`` trace and the legacy path
    keep the stage's id. L1-L3 ids are bounded already (a file id and a line range).
    """
    if block.level is not ContextLevel.L4:
        return block
    digest = hashlib.sha256(block.block_id.encode("utf-8")).hexdigest()[:16]
    revision = (block.source.revision or "")[:12]
    return replace(block, block_id=f"L4:{revision}:{digest}")


@dataclass(frozen=True)
class ContextOmission:
    """Something that was not shown and why; an ignored file is counted, never named.

    ``path`` is canonical and may be listed for a model. A name rejected by the path
    contract is kept only in ``diagnostic_path``, for the trace and the UI.
    """

    reason: str
    path: str | None = None
    count: int = 1
    diagnostic_path: str | None = None


@dataclass(frozen=True)
class RetrievedBlock:
    """Unchanged code of a graph candidate, read at the PR side (ADR 0001 §9).

    ``source.reason`` is the selection reason. The edge kind and the commit of the index
    are metadata of the selection, never the revision of the text.

    ``definitions`` are the sources of the base definitions a place of a broken reference
    read: it is shown with them or not at all (CVS §3.5), and a definition is shown once,
    after the first place that read it. Sources, not ids: the snapshot path renames the
    blocks (``snapshot_retrieved``) and keeps them.
    """

    block_id: str
    level: ContextLevel
    source: SourceRef
    representation: Representation
    text: str
    tokens: int
    edge_kind: EdgeKind
    index_commit_sha: str
    definitions: tuple[SourceRef, ...] = ()


def definitions_read_by(
    blocks: tuple[RetrievedBlock, ...], places: Iterable[RetrievedBlock]
) -> tuple[RetrievedBlock, ...]:
    """The blocks of ``blocks`` that a block of ``places`` read, in the order of ``blocks``.

    The one place → definitions relation (CVS §3.5): a place, the block of a broken
    reference that no block of its slot reads, is shown with the base definitions it read
    or not at all. ``places`` may also hold definitions, which read nothing. By source, not
    id (``RetrievedBlock.definitions``).
    """
    read = {source for place in places for source in place.definitions}
    return tuple(block for block in blocks if block.source in read)


def snapshot_retrieved(block: RetrievedBlock) -> RetrievedBlock:
    """``block`` as the snapshot path shows, records and cites it.

    The stage's RAG id embeds the path (``RAG:{path}:{ranges}``), so a long path passes
    the 128-character limit of a v2 ``EvidenceRef``. The snapshot path names it as it
    names an L4 block (``snapshot_block``): by its revision, which carries the side (the
    base for LEFT, the head for RIGHT), and a digest of that id. The payload, its
    ``context.build`` trace and the legacy path keep the stage's id.
    """
    digest = hashlib.sha256(block.block_id.encode("utf-8")).hexdigest()[:16]
    revision = (block.source.revision or "")[:12]
    return replace(block, block_id=f"{ContextLevel.RAG.value}:{revision}:{digest}")


@dataclass(frozen=True)
class RagPlan:
    """The RAG gate found a usable index and a prompt that shows retrieved blocks: the
    build fills the RAG slot. A block carries the commit of its own graph read."""

    # The pinned prompt shows the comments of a retrieved block as markers (#498):
    # ``hides_retrieved_comments`` decides it for the review and for the eval build alike.
    hide_comments: bool = False
    # Likewise for the bare strings: ``hides_retrieved_strings`` decides it (#498).
    hide_strings: bool = False


@dataclass(frozen=True)
class RagStats:
    """What the RAG slot of one build did, for ``context.rag``; it names no path.

    ``index`` is the status read with the graph hints; ``None`` when the build returned
    before the slot, and ``reason`` says why (M8), or when the slot failed: then
    ``error_type`` and ``error_message`` say how, and the slot holds no block. Every
    candidate is counted once: confirmed, or dropped under one reason. ``tokens`` is what
    the slot holds.
    """

    index: RagIndex | None = None
    reason: str | None = None
    confirmed: int = 0
    dropped: Mapping[str, int] = field(default_factory=dict)
    tokens: int = 0
    error_type: str | None = None
    error_message: str = ""

    @property
    def found(self) -> int:
        return self.confirmed + sum(self.dropped.values())


def _rag_slot_error(exc: Exception) -> RagStats:
    return RagStats(error_type=type(exc).__name__, error_message=REDACTED_STEP_ERROR_MESSAGE)


@dataclass(frozen=True)
class ReviewContextPayload:
    status: ContextStatus
    reason: str | None
    policy_snapshot_id: UUID
    policy_digest: str
    diff_digest: str
    blocks: tuple[ContextBlock, ...]
    omissions: tuple[ContextOmission, ...]
    imports: tuple[ImportRef, ...]
    levels_present: tuple[ContextLevel, ...]
    reviewable_lines: int
    ignored_files: int
    tokens_used: int
    # Graph candidates of the RAG slot: no diff file holds them (ADR 0001 §2).
    retrieved: tuple[RetrievedBlock, ...] = ()
    # None without a RAG plan.
    rag: RagStats | None = None
    # Catalog budget failure codes swallowed while building optional context.
    degraded_error_codes: tuple[str, ...] = ()


class RevisionSource(Protocol):
    """Files of one repository revision; a read failure raises."""

    async def tree(self, revision: str) -> RevisionTree: ...

    async def read_blob(self, blob_sha: str) -> bytes: ...


class AstFactsCache(Protocol):
    """Facts by blob; a miss or a broken cache returns ``None`` and never fails a run."""

    async def get(self, blob_sha: str, language: AstLanguage) -> AstFacts | None: ...

    async def put(self, blob_sha: str, language: AstLanguage, facts: AstFacts) -> None: ...


def _file_priority(file: DiffFile, path: str, rules: tuple[ReviewRule, ...]) -> float:
    weight = _kind_weight(path) * math.log(file.additions + file.deletions + 1)
    return weight * 1.5 if any(_matches_rule(path, rule) for rule in rules) else weight


def _hunk_text(hunk: DiffHunk, rows: int | None = None) -> str:
    header = f"@@ -{hunk.old_start},{hunk.old_count} +{hunk.new_start},{hunk.new_count} @@"
    shown = hunk.rows if rows is None else hunk.rows[:rows]
    return "\n".join([header, *(_ROW_PREFIX[row.kind] + row.text for row in shown)])


def _merge(ranges: list[LineRange]) -> list[LineRange]:
    merged: list[LineRange] = []
    for item in sorted(ranges, key=lambda value: value.start_line):
        if merged and item.start_line <= merged[-1].end_line + 1:
            merged[-1] = LineRange(merged[-1].start_line, max(merged[-1].end_line, item.end_line))
        else:
            merged.append(item)
    return merged


def _retrieved_block(place: RetrievedPlace) -> RetrievedBlock:
    ranges = ",".join(f"{item.start_line}-{item.end_line}" for item in place.source.ranges)
    return RetrievedBlock(
        block_id=f"{ContextLevel.RAG.value}:{place.source.path}:{ranges}",
        level=ContextLevel.RAG,
        source=place.source,
        # A signature never supports a claim about the body it does not show.
        representation=Representation.SIGNATURE if place.signature else Representation.EXACT_LINES,
        text=place.text,
        tokens=place.tokens,
        edge_kind=place.edge_kind,
        index_commit_sha=place.index_commit_sha,
        definitions=tuple(item.source for item in place.definitions),
    )


def _shows_its_lines(block: RetrievedBlock) -> bool:
    """The text of ``block`` is its source lines, one text line per line of its ranges.

    ``rag_context`` cuts it so; the excerpt render numbers each text line by its source
    line and refuses, terminally, a block with lines but another count of text lines
    (``prompt_builder._render_excerpt``). Such a place is dropped before it, not the run.
    """
    lines = sum(item.end_line - item.start_line + 1 for item in block.source.ranges)
    return not lines or len(block.text.split("\n")) == lines


class _Files:
    """Guarded access to the files of the head revision, with facts and limits."""

    def __init__(
        self,
        *,
        tree: RevisionTree,
        source: RevisionSource,
        parser: SourceParser,
        cache: AstFactsCache | None,
        denied: Callable[[str], bool],
    ) -> None:
        self._tree = tree
        self._source = source
        self._parser = parser
        self._cache = cache
        self._denied = denied
        self._texts: dict[str, str | FileUnavailable] = {}
        self._facts: dict[str, AstFacts | FileUnavailable] = {}
        self.degraded_error_codes: list[str] = []
        self.imported: set[str] = set()
        self.changed: set[str] = set()
        # Changed files past the limit of AST files: an import does not bring them back.
        self.over_limit: set[str] = set()

    @property
    def loaded_texts(self) -> Mapping[str, str | FileUnavailable]:
        """What this run read so far, for RAG to reuse without a read of its own."""
        return self._texts

    @property
    def loaded_facts(self) -> Mapping[str, AstFacts | FileUnavailable]:
        return self._facts

    async def text(self, path: str, blob_sha: str | None = None) -> str | FileUnavailable:
        if path in self._texts:
            return self._texts[path]
        result: str | FileUnavailable
        sha = blob_sha or self._tree.blob_shas.get(path)
        if self._denied(path):
            result = FileUnavailable("excluded")
        elif sha is None:
            result = FileUnavailable("missing")
        else:
            try:
                raw = await self._source.read_blob(sha)
            except Exception as exc:
                if isinstance(exc, (RunCancelled, PolicyError, RequiredSourceUnavailable)) or (
                    isinstance(exc, RunFailure) and exc.error_code == "deadline_exceeded"
                ):
                    raise
                # Extra context is best effort: the diff itself stays available.
                _LOGGER.warning("Context file read failed blob_sha=%s", sha, exc_info=True)
                if (
                    code := degraded_budget_error_code(exc)
                ) is not None and code not in self.degraded_error_codes:
                    self.degraded_error_codes.append(code)
                result = FileUnavailable("source_read_failed")
            else:
                result = checked_source(raw)
        self._texts[path] = result
        return result

    async def service_text(self, path: str) -> str | FileUnavailable:
        """A file read only to resolve imports (``go.mod``); counts toward the file limit."""
        if path not in self.imported:
            if len(self.imported) >= MAX_IMPORTED_FILES:
                return FileUnavailable(AstFailureReason.AST_LIMIT.value)
            self.imported.add(path)
        return await self.text(path)

    async def facts_for(self, path: str) -> AstFacts | FileUnavailable:
        """Facts of a file reached through an import; counts toward the file limit."""
        if path in self.over_limit:
            return FileUnavailable(AstFailureReason.AST_LIMIT.value)
        if path not in self.changed and path not in self.imported:
            if len(self.imported) >= MAX_IMPORTED_FILES:
                return FileUnavailable(AstFailureReason.AST_LIMIT.value)
            self.imported.add(path)
        return await self.facts(path)

    async def facts(self, path: str, blob_sha: str | None = None) -> AstFacts | FileUnavailable:
        if path in self._facts:
            return self._facts[path]
        result = await self._load_facts(path, blob_sha)
        self._facts[path] = result
        return result

    async def _load_facts(self, path: str, blob_sha: str | None) -> AstFacts | FileUnavailable:
        # The guard runs before the cache: a cached blob is not a permission to show it.
        return await guarded_facts(
            path,
            lambda: self.text(path, blob_sha),
            blob_sha=blob_sha or self._tree.blob_shas.get(path),
            parser=self._parser,
            cache=self._cache,
        )


class BuildReviewContext:
    """Build the context payload of one run from its diff map and policy snapshot."""

    def __init__(
        self,
        *,
        source: RevisionSource,
        parser: SourceParser,
        counter: TokenCounter,
        cache: AstFactsCache | None = None,
        builtin_excluded: Callable[[str], bool] = lambda path: False,
        retriever: GraphRetriever | None = None,
        rag_blobs: CachedBlobSource | None = None,
    ) -> None:
        self._source = source
        self._parser = parser
        self._counter = counter
        self._cache = cache
        self._builtin_excluded = builtin_excluded
        self._retriever = retriever
        self._rag_blobs = rag_blobs
        self._selector = self._rag_selector()

    def _rag_selector(self) -> ReverseEdgeSelector | None:
        # The RAG sources of the run; the slot is filled only for a RAG plan. The base of a
        # broken reference is listed by the same revision source.
        if self._retriever is None or self._rag_blobs is None:
            return None
        return ReverseEdgeSelector(
            retriever=self._retriever,
            blobs=self._rag_blobs,
            parser=self._parser,
            cache=self._cache,
            counter=self._counter,
            trees=self._source,
        )

    def with_counter(self, counter: TokenCounter) -> Self:
        """The same build counting every block, the RAG slot included, with ``counter``.

        A copy, so every collaborator (a subclass's own too) is kept; only the counter and
        the selector that counts with it are replaced.
        """
        build = copy.copy(self)
        build._counter = counter
        build._selector = build._rag_selector()
        return build

    async def execute(
        self,
        *,
        diff_map: DiffMap,
        snapshot: PolicySnapshot,
        matcher: IgnoreMatcher,
        ignore: IgnoreResult,
        rules: tuple[ReviewRule, ...] = (),
        token_budget: int,
        rag: RagPlan | None = None,
    ) -> ReviewContextPayload:
        selector = None if rag is None else self._selector
        if rag is not None and selector is None:
            raise ValueError("a RAG plan needs the graph retriever and the RAG blob source")
        state = _BuildState(
            diff_map=diff_map,
            snapshot=snapshot,
            matcher=matcher,
            ignore=ignore,
            rules=rules,
            rag=rag,
            builtin_excluded=self._builtin_excluded,
            remaining=token_budget,
        )
        allowed = self._classify_diff_files(state)
        early = _early_stop_payload(state, allowed)
        if early is not None:
            return early
        allowed.sort(key=lambda item: (-_file_priority(item[0], item[1], rules), item[1]))
        if self._build_l1_blocks(state, allowed):
            return state.payload(ContextStatus.REVIEW, "budget", stats=RagStats(reason="budget"))
        tree = await self._load_tree(state)
        if tree is None:
            return state.payload(
                ContextStatus.REVIEW,
                "tree_unavailable",
                stats=RagStats(reason="tree_unavailable"),
            )
        imports, windows, texts, stats = await self._populate_context(state, tree, allowed)
        self._add_l2_l3_blocks(state, allowed, texts, windows)
        return state.payload(ContextStatus.REVIEW, None, tuple(imports), stats)

    async def _populate_context(
        self, state: _BuildState, tree: RevisionTree, allowed: list[tuple[DiffFile, str]]
    ) -> tuple[list[ImportRef], dict[str, list[LineRange]], dict[str, list[str]], RagStats | None]:
        files, go_module, resolver = await self._setup_files(tree, state, allowed)
        try:
            imports, windows, texts, changed = await self._collect_l4_and_changed(
                allowed, files, resolver, state.omissions
            )
            displayed = await self._add_l4_blocks(state, files, imports)
            rag_ctx = _RagSlotInput(tree, go_module, changed, files, displayed)
            selector = None if state.rag is None else self._selector
            stats = await self._run_rag_slot(selector, state, rag_ctx)
        finally:
            for code in files.degraded_error_codes:
                state.record_degraded(code)
            await self._parser.aclose()
        return imports, windows, texts, stats

    def _classify_diff_files(self, state: _BuildState) -> list[tuple[DiffFile, str]]:
        allowed: list[tuple[DiffFile, str]] = []
        for file in state.diff_map.files:
            path = self._classify_one_file(state, file)
            if path is not None:
                allowed.append((file, path))
        if state.ignored:
            state.omissions.append(ContextOmission("ignored", count=state.ignored))
        state.reviewable = sum(file.additions + file.deletions for file, _ in allowed)
        return allowed

    def _classify_one_file(self, state: _BuildState, file: DiffFile) -> str | None:
        path = file.new_path or file.old_path or ""
        if file.omission_reason is not None:
            state.omissions.append(
                ContextOmission(
                    file.omission_reason.value,
                    diagnostic_path=file.provider_new_path or file.provider_old_path,
                )
            )
            return None
        if self._is_ignored_file(file, state.ignore):
            state.ignored += 1
            return None
        if not has_reviewable_hunks(file):
            state.omissions.append(ContextOmission(f"patch_{file.patch_state.value}", path))
            return None
        if file.patch_state is PatchState.TRUNCATED:
            state.omissions.append(ContextOmission(f"patch_{file.patch_state.value}", path))
        return path

    def _is_ignored_file(self, file: DiffFile, ignore: IgnoreResult) -> bool:
        if ignore.decision_for(file.file_id) is not None:
            return True
        # The deny-set of the run already holds both names of a file that a
        # built-in exclusion withholds.
        return any(
            item in ignore.denied_paths or self._builtin_excluded(item)
            for item in (file.old_path, file.new_path)
            if item
        )

    def _build_l1_blocks(self, state: _BuildState, allowed: list[tuple[DiffFile, str]]) -> bool:
        # L1: the diff itself; whole hunks first, then an explicit prefix of the last one.
        truncated = False
        for file, path in allowed:
            for hunk in file.hunks:
                if truncated:
                    state.omissions.append(ContextOmission("budget", path))
                    break
                block = self._hunk_block(state.diff_map, file, hunk, _hunk_text(hunk), cut=False)
                if block is None:
                    # Removed text of an unknown old revision has no confirmed source.
                    state.omissions.append(ContextOmission("old_revision_unknown", path))
                    continue
                if state.take(block):
                    continue
                truncated = True
                self._take_cut_hunk(state, file, path, hunk)
        return truncated

    def _take_cut_hunk(self, state: _BuildState, file: DiffFile, path: str, hunk: DiffHunk) -> None:
        rows = self._fitting_rows(hunk, state.remaining)
        cut = (
            self._hunk_block(state.diff_map, file, hunk, _hunk_text(hunk, rows), cut=True)
            if rows
            else None
        )
        if cut is None or not state.take(cut):
            state.omissions.append(ContextOmission("budget", path))

    async def _load_tree(self, state: _BuildState) -> RevisionTree | None:
        try:
            return await self._source.tree(state.diff_map.head_sha)
        except Exception as exc:
            if isinstance(exc, (RunCancelled, PolicyError, RequiredSourceUnavailable)) or (
                isinstance(exc, RunFailure) and exc.error_code == "deadline_exceeded"
            ):
                raise
            _LOGGER.warning(
                "Context tree read failed head_sha=%s", state.diff_map.head_sha, exc_info=True
            )
            state.record_degraded(exc)
            state.omissions.append(ContextOmission("tree_unavailable"))
            return None

    async def _setup_files(
        self,
        tree: RevisionTree,
        state: _BuildState,
        allowed: list[tuple[DiffFile, str]],
    ) -> tuple[_Files, str | None, ImportResolver]:
        files = _Files(
            tree=tree,
            source=self._source,
            parser=self._parser,
            cache=self._cache,
            denied=state.denied,
        )
        files.changed = {path for file, path in allowed if file.new_path is not None}
        files.over_limit = {
            path
            for position, (file, path) in enumerate(allowed)
            if position >= MAX_AST_FILES and file.new_path is not None
        }
        go_module = None
        if "go.mod" in tree.blob_shas and any(path.endswith(".go") for _, path in allowed):
            go_mod = await files.service_text("go.mod")
            go_module = None if isinstance(go_mod, FileUnavailable) else go_module_path(go_mod)
        return files, go_module, ImportResolver(tree=tree, provider=files, go_module=go_module)

    async def _collect_l4_and_changed(
        self,
        allowed: list[tuple[DiffFile, str]],
        files: _Files,
        resolver: ImportResolver,
        omissions: list[ContextOmission],
    ) -> tuple[
        list[ImportRef],
        dict[str, list[LineRange]],
        dict[str, list[str]],
        list[tuple[DiffFile, AstFacts]],
    ]:
        imports: list[ImportRef] = []
        windows: dict[str, list[LineRange]] = {}
        texts: dict[str, list[str]] = {}
        # The PR files with head facts, in their L4 order: the targets of RAG.
        changed: list[tuple[DiffFile, AstFacts]] = []
        for position, (file, path) in enumerate(allowed):
            if file.new_path is None:
                continue
            loaded = await self._inspect_changed_file(position, file, path, files, omissions)
            if loaded is None:
                continue
            lines, facts = loaded
            texts[path] = lines
            size = len(lines) - (1 if lines[-1] == "" else 0)
            radius = WIDE_WINDOW_LINES if size > FULL_FILE_MAX_LINES else WINDOW_LINES
            windows[path] = self._windows(file, lines, facts, radius)
            if isinstance(facts, AstFacts):
                touched = affected_symbols(facts, file).symbols
                imports.extend(
                    await resolver.resolve(importer_path=path, facts=facts, symbols=touched)
                )
                changed.append((file, facts))
        return imports, windows, texts, changed

    async def _inspect_changed_file(
        self,
        position: int,
        file: DiffFile,
        path: str,
        files: _Files,
        omissions: list[ContextOmission],
    ) -> tuple[list[str], AstFacts | FileUnavailable] | None:
        content = await files.text(path, file.blob_sha)
        if isinstance(content, FileUnavailable):
            omissions.append(ContextOmission(content.reason, path))
            return None
        facts: AstFacts | FileUnavailable = FileUnavailable("unsupported_language")
        if language_for_path(path) is not None:
            if position >= MAX_AST_FILES:
                facts = FileUnavailable(AstFailureReason.AST_LIMIT.value)
            else:
                facts = await files.facts(path, file.blob_sha)
            if isinstance(facts, FileUnavailable):
                omissions.append(ContextOmission(facts.reason, path))
        return content.split("\n"), facts

    async def _add_l4_blocks(
        self, state: _BuildState, files: _Files, imports: list[ImportRef]
    ) -> set[str]:
        # L4: signatures and doc ranges of the definitions the changed code imports.
        ast_budget = AST_CONTEXT_MAX_TOKENS
        shown: set[str] = set()
        # Only a definition L4 displays hides its RAG place; an omitted one does not.
        displayed: set[str] = set()
        for ref in imports:
            if ref.resolution is not ImportResolution.RESOLVED:
                continue
            for symbol in ref.resolved_symbols:
                if symbol.symbol_id in shown:
                    continue
                shown.add(symbol.symbol_id)
                ast_budget = await self._take_l4_symbol(state, files, symbol, ast_budget, displayed)
        return displayed

    async def _take_l4_symbol(
        self,
        state: _BuildState,
        files: _Files,
        symbol: SymbolRef,
        ast_budget: int,
        displayed: set[str],
    ) -> int:
        excerpt = await self._symbol_block(state.diff_map, files, symbol)
        if isinstance(excerpt, str):
            state.omissions.append(ContextOmission(excerpt, symbol.path))
        elif excerpt.tokens > ast_budget or not state.take(excerpt):
            state.omissions.append(ContextOmission("ast_limit", symbol.path))
        else:
            ast_budget -= excerpt.tokens
            displayed.add(symbol.symbol_id)
        return ast_budget

    async def _run_rag_slot(
        self,
        selector: ReverseEdgeSelector | None,
        state: _BuildState,
        rag_ctx: _RagSlotInput,
    ) -> RagStats | None:
        # RAG: graph candidates in what L1 and L4 left; it displaces only L2 and L3,
        # which come after it (ADR 0001 §9).
        candidates: RagCandidates | None = None
        stats: RagStats | None = None
        if selector is not None:
            candidates, stats = await self._select_rag_candidates(selector, state, rag_ctx)
        if candidates is not None:
            for code in candidates.degraded_error_codes:
                state.record_degraded(code)
        if self._rag_blobs is not None:
            for code in self._rag_blobs.degraded_error_codes:
                state.record_degraded(code)
        if candidates is not None:
            stats = _apply_rag_candidates(state, candidates)
        return stats

    async def _select_rag_candidates(
        self,
        selector: ReverseEdgeSelector,
        state: _BuildState,
        rag_ctx: _RagSlotInput,
    ) -> tuple[RagCandidates | None, RagStats | None]:
        try:
            candidates = await selector.select(
                diff_map=state.diff_map,
                tree=rag_ctx.tree,
                go_module=rag_ctx.go_module,
                changed=rag_ctx.changed,
                loaded_texts=rag_ctx.files.loaded_texts,
                loaded_facts=rag_ctx.files.loaded_facts,
                shown=rag_ctx.displayed,
                denied=state.denied,
                hide_comments=state.rag is not None and state.rag.hide_comments,
                hide_strings=state.rag is not None and state.rag.hide_strings,
            )
        except Exception as exc:
            if ends_the_run(exc):
                raise
            # Optional like the other levels: the slot stays empty, L2 and L3 go on.
            _LOGGER.warning("RAG slot failed head_sha=%s", state.diff_map.head_sha, exc_info=True)
            state.record_degraded(exc)
            return None, _rag_slot_error(exc)
        return candidates, None

    def _add_l2_l3_blocks(
        self,
        state: _BuildState,
        allowed: list[tuple[DiffFile, str]],
        texts: dict[str, list[str]],
        windows: dict[str, list[LineRange]],
    ) -> None:
        # L2 windows, then L3: a full file replaces the windows of that file.
        only_auxiliary = all(_kind_weight(path) < 1.0 for _, path in allowed)
        for file, path in allowed:
            lines = texts.get(path, [])
            if not lines:
                continue
            if self._try_full_file(state, file, path, lines, only_auxiliary):
                continue
            for item in windows.get(path, []):
                text = "\n".join(lines[item.start_line - 1 : item.end_line])
                block = self._excerpt(
                    state.diff_map, file, path, ContextLevel.L2, item, text, "window"
                )
                if not state.take(block):
                    state.omissions.append(ContextOmission("budget", path))
                    break

    def _try_full_file(
        self,
        state: _BuildState,
        file: DiffFile,
        path: str,
        lines: list[str],
        only_auxiliary: bool,
    ) -> bool:
        count = len(lines) - (1 if lines[-1] == "" else 0)
        full_text = "\n".join(lines[:count])
        full_tokens = self._counter.count(full_text)
        eligible = (
            count <= FULL_FILE_MAX_LINES
            and full_tokens <= FULL_FILE_MAX_TOKENS
            and (only_auxiliary or _kind_weight(path) == 1.0)
        )
        if not (eligible and count):
            return False
        block = self._excerpt(
            state.diff_map, file, path, ContextLevel.L3, LineRange(1, count), full_text, "full_file"
        )
        return state.take(block)

    def _hunk_block(
        self, diff_map: DiffMap, file: DiffFile, hunk: DiffHunk, text: str, *, cut: bool
    ) -> ContextBlock | None:
        refs = hunk_source_refs(diff_map, file, hunk)
        if not refs:
            return None
        return ContextBlock(
            block_id=f"L1:{hunk.hunk_id}",
            level=ContextLevel.L1,
            file_id=file.file_id,
            source=refs[0],
            representation=Representation.EXACT_LINES,
            text=text,
            tokens=self._counter.count(text),
            truncated=cut,
            related_sources=refs[1:],
        )

    def _fitting_rows(self, hunk: DiffHunk, budget: int) -> int:
        """The longest row prefix of a hunk that fits the remaining budget."""
        low, high = 0, len(hunk.rows)
        while low < high:
            middle = (low + high + 1) // 2
            if self._counter.count(_hunk_text(hunk, middle)) <= budget:
                low = middle
            else:
                high = middle - 1
        return low

    def _windows(
        self,
        file: DiffFile,
        lines: list[str],
        facts: AstFacts | FileUnavailable,
        radius: int = WINDOW_LINES,
    ) -> list[LineRange]:
        """Lines to show around the changes: a whole small symbol, else a line window."""
        last = len(lines) - (1 if lines and lines[-1] == "" else 0)
        if last < 1:
            return []
        ranges: list[LineRange] = []
        covered: list[LineRange] = []
        if isinstance(facts, AstFacts):
            for symbol in affected_symbols(facts, file).symbols:
                declaration = symbol.declaration_range
                size = declaration.end_line - declaration.start_line + 1
                text = "\n".join(lines[declaration.start_line - 1 : declaration.end_line])
                whole = (
                    symbol.kind in _ENCLOSING_KINDS
                    and symbol.complete
                    and size <= FRAGMENT_MAX_LINES
                    and declaration.end_line <= last
                    and self._counter.count(text) <= FRAGMENT_MAX_TOKENS
                )
                if whole:
                    covered.append(declaration)
        ranges.extend(covered)
        for hunk in file.hunks:
            first = max(hunk.new_start, 1)
            final = min(max(hunk.new_start + hunk.new_count - 1, first), last)
            inside = any(item.start_line <= first and final <= item.end_line for item in covered)
            window = None if inside else self._window(lines, first, final, radius, last)
            if window is not None:
                ranges.append(window)
        return self._merge_within_limits(ranges, lines)

    def _fits(self, lines: list[str], item: LineRange) -> bool:
        """Whether a fragment respects the per-fragment limits of lines and tokens."""
        if item.end_line - item.start_line + 1 > FRAGMENT_MAX_LINES:
            return False
        text = "\n".join(lines[item.start_line - 1 : item.end_line])
        return self._counter.count(text) <= FRAGMENT_MAX_TOKENS

    def _window(
        self, lines: list[str], first: int, final: int, radius: int, last: int
    ) -> LineRange | None:
        """The widest window around a hunk that fits a fragment, or none at all.

        The expansion is reduced until the fragment fits. A hunk that does not fit by
        itself gets no window: the diff block already shows its lines.
        """
        if first > last or not self._fits(lines, LineRange(first, final)):
            return None
        low, high = 0, radius
        while low < high:
            middle = (low + high + 1) // 2
            candidate = LineRange(max(1, first - middle), min(last, final + middle))
            if self._fits(lines, candidate):
                low = middle
            else:
                high = middle - 1
        return LineRange(max(1, first - low), min(last, final + low))

    def _merge_within_limits(self, ranges: list[LineRange], lines: list[str]) -> list[LineRange]:
        """Join touching fragments only while the result still fits one fragment."""
        merged: list[LineRange] = []
        for item in sorted(ranges, key=lambda value: (value.start_line, value.end_line)):
            if not merged or item.start_line > merged[-1].end_line + 1:
                merged.append(item)
                continue
            previous = merged[-1]
            if item.end_line <= previous.end_line:
                continue
            union = LineRange(previous.start_line, item.end_line)
            if self._fits(lines, union):
                merged[-1] = union
            else:
                # Kept apart and without a repeated line.
                merged.append(LineRange(previous.end_line + 1, item.end_line))
        return merged

    def _excerpt(
        self,
        diff_map: DiffMap,
        file: DiffFile,
        path: str,
        level: ContextLevel,
        lines: LineRange,
        text: str,
        reason: str,
    ) -> ContextBlock:
        old_path = file.old_path
        return ContextBlock(
            block_id=f"{level.value}:{file.file_id}:{lines.start_line}-{lines.end_line}",
            level=level,
            file_id=file.file_id,
            source=SourceRef(
                role=SourceRole.SOURCE_EXCERPT,
                repository_id=diff_map.repository_id,
                revision=diff_map.head_sha,
                path=path,
                blob_sha=file.blob_sha,
                origin_paths=(old_path,) if old_path is not None and old_path != path else (),
                side=DiffSide.RIGHT,
                ranges=(lines,),
                reason=reason,
            ),
            representation=Representation.EXACT_LINES,
            text=text,
            tokens=self._counter.count(text),
            truncated=False,
        )

    async def _symbol_block(
        self, diff_map: DiffMap, files: _Files, symbol: SymbolRef
    ) -> ContextBlock | str:
        text = await files.text(symbol.path)
        if isinstance(text, FileUnavailable):
            return text.reason
        lines = text.split("\n")
        ranges = _merge([*symbol.docstring_ranges, *symbol.signature_ranges])
        shown = sum(item.end_line - item.start_line + 1 for item in ranges)
        body = "\n".join(
            line for item in ranges for line in lines[item.start_line - 1 : item.end_line]
        )
        tokens = self._counter.count(body)
        if not symbol.complete or shown > FRAGMENT_MAX_LINES or tokens > FRAGMENT_MAX_TOKENS:
            return AstFailureReason.AST_LIMIT.value
        return ContextBlock(
            block_id=f"L4:{symbol.symbol_id}",
            level=ContextLevel.L4,
            file_id=None,
            source=SourceRef(
                role=SourceRole.AST_EXCERPT,
                repository_id=diff_map.repository_id,
                revision=symbol.revision,
                path=symbol.path,
                blob_sha=symbol.blob_sha,
                origin_paths=(),
                side=DiffSide.RIGHT,
                ranges=tuple(ranges),
                reason="imported_definition",
            ),
            # A signature never supports a claim about the body it does not show.
            representation=Representation.SIGNATURE,
            text=body,
            tokens=tokens,
            truncated=False,
        )


@dataclass(frozen=True)
class _RagSlotInput:
    tree: RevisionTree
    go_module: str | None
    changed: list[tuple[DiffFile, AstFacts]]
    files: _Files
    displayed: set[str]


@dataclass
class _BuildState:
    diff_map: DiffMap
    snapshot: PolicySnapshot
    matcher: IgnoreMatcher
    ignore: IgnoreResult
    rules: tuple[ReviewRule, ...]
    rag: RagPlan | None
    builtin_excluded: Callable[[str], bool]
    remaining: int
    omissions: list[ContextOmission] = field(default_factory=list)
    retrieved: list[RetrievedBlock] = field(default_factory=list)
    degraded_error_codes: list[str] = field(default_factory=list)
    blocks: list[ContextBlock] = field(default_factory=list)
    ignored: int = 0
    reviewable: int = 0

    def denied(self, path: str) -> bool:
        return (
            not is_supported_path(path)
            or path in self.ignore.denied_paths
            or self.builtin_excluded(path)
            or self.matcher.match(path) is not None
        )

    def record_degraded(self, exc_or_code: BaseException | str | None) -> None:
        code = (
            degraded_budget_error_code(exc_or_code)
            if isinstance(exc_or_code, BaseException)
            else exc_or_code
        )
        if code is not None and code not in self.degraded_error_codes:
            self.degraded_error_codes.append(code)

    def take(self, block: ContextBlock) -> bool:
        if block.tokens > self.remaining:
            return False
        self.remaining -= block.tokens
        self.blocks.append(block)
        return True

    def payload(
        self,
        status: ContextStatus,
        reason: str | None,
        imports: tuple[ImportRef, ...] = (),
        stats: RagStats | None = None,
    ) -> ReviewContextPayload:
        every_block: tuple[ContextBlock | RetrievedBlock, ...] = (*self.blocks, *self.retrieved)
        return ReviewContextPayload(
            status=status,
            reason=reason,
            policy_snapshot_id=self.snapshot.snapshot_id,
            policy_digest=self.snapshot.policy_digest,
            diff_digest=self.diff_map.digest,
            blocks=tuple(self.blocks),
            omissions=tuple(self.omissions),
            imports=imports,
            levels_present=tuple(
                level for level in ContextLevel if any(b.level is level for b in every_block)
            ),
            reviewable_lines=self.reviewable,
            ignored_files=self.ignored,
            tokens_used=sum(block.tokens for block in every_block),
            retrieved=tuple(self.retrieved),
            # A build that returns before the RAG slot still reports it (M8): no
            # counter, and the reason of the return.
            rag=None if self.rag is None else stats or RagStats(reason=reason),
            degraded_error_codes=tuple(self.degraded_error_codes),
        )


def _early_stop_payload(
    state: _BuildState, allowed: list[tuple[DiffFile, str]]
) -> ReviewContextPayload | None:
    # Completeness first: an empty list the provider does not confirm is not "no changes".
    if not state.diff_map.file_list_complete:
        return state.payload(ContextStatus.SUMMARY_ONLY, "diff_inventory_incomplete")
    if not state.diff_map.files:
        return state.payload(ContextStatus.NO_CHANGES, "no_changes")
    if not allowed:
        if state.ignored and len(state.omissions) == 1:
            return state.payload(ContextStatus.ALL_CHANGES_IGNORED, "all_changes_ignored")
        # Nothing can be reviewed line by line, and it is not because of ignore.
        return state.payload(ContextStatus.SUMMARY_ONLY, "no_reviewable_files")
    # Direct-caller guard (#313): ReviewContextStage stops before the build via
    # _summary_only_reason, so worker runs never reach this branch.
    if state.reviewable > MAX_DIFF_LINES:
        return state.payload(ContextStatus.SUMMARY_ONLY, "diff_too_large")
    return None


def _apply_rag_candidates(state: _BuildState, candidates: RagCandidates) -> RagStats:
    state.omissions.extend(
        ContextOmission(item.reason, item.path, item.count) for item in candidates.omissions
    )
    slot = min(RAG_CONTEXT_MAX_TOKENS, state.remaining)
    # A confirmed candidate stays confirmed when a place of it does not fit or is not its
    # lines. A place goes in with the base definitions it read or not at all, and a
    # definition once.
    over_slot: dict[str | None, int] = {}
    not_its_lines: dict[str | None, int] = {}
    admitted: set[str] = set()
    for place in candidates.places:
        slot = _admit_rag_place(
            state, place, slot, admitted, not_its_lines=not_its_lines, over_slot=over_slot
        )
    _append_counts(state.omissions, RAG_CANDIDATE_MISSING, not_its_lines)
    _append_counts(state.omissions, RAG_LIMIT, over_slot)
    return RagStats(
        index=candidates.index,
        confirmed=candidates.confirmed,
        dropped=candidates.dropped,
        tokens=sum(block.tokens for block in state.retrieved),
    )


def _admit_rag_place(
    state: _BuildState,
    place: RetrievedPlace,
    slot: int,
    admitted: set[str],
    *,
    not_its_lines: dict[str | None, int],
    over_slot: dict[str | None, int],
) -> int:
    members = [_retrieved_block(item) for item in (place, *place.definitions)]
    if not all(map(_shows_its_lines, members)):
        key = place.source.path
        not_its_lines[key] = not_its_lines.get(key, 0) + 1
        return slot
    group = [block for block in members if block.block_id not in admitted]
    tokens = sum(block.tokens for block in group)
    if tokens > slot:
        over_slot[place.source.path] = over_slot.get(place.source.path, 0) + 1
        return slot
    state.remaining -= tokens
    state.retrieved.extend(group)
    admitted.update(block.block_id for block in group)
    return slot - tokens


def _append_counts(
    omissions: list[ContextOmission], reason: str, counts: dict[str | None, int]
) -> None:
    omissions.extend(ContextOmission(reason, item, count) for item, count in counts.items())
