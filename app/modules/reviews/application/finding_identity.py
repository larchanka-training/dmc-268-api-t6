"""Cross-run finding identity, anchor hashing, and Pass 6b dedup (#321 Part 1).

Implements ``docs/INCREMENTAL_REVIEW_AND_LIMITS_SPEC.md`` §2.2, §2.3, and §3.1–§3.2
without VCS calls or thread resolution (GraphQL cleanup belongs to Part 2).
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from app.modules.reviews.application.diff_map import DiffFile, DiffMap, RowKind

if TYPE_CHECKING:
    from app.modules.reviews.application.findings_post_processor import ProcessedFinding

PublicationAction = Literal["publish_inline", "publish_body", "suppressed_duplicate", "dropped"]
ACTIVE_SUPPRESSING_STATUSES: frozenset[str] = frozenset(
    {"ACTIVE", "PERSISTING", "HUMAN_DISCUSSION", "RESOLVED_BY_USER"}
)

_CLAIM_SPLIT_RE = re.compile(r"[\W_]+")
type BaseIdentityKey = tuple[str, str, str, str, str, str | None]


@dataclass(frozen=True)
class PublishedInlineEntry:
    """One previously published inline comment row for cross-run dedup (§3.1)."""

    comment_id: UUID
    finding_fingerprint: str | None
    file_path: str
    side: str
    rule_name: str | None
    line_start: int
    line_end: int | None
    occurrence_index: int
    anchor_code_hash: str | None
    title: str
    category: str
    severity: str
    thread_status: str
    created_at: datetime


@dataclass(frozen=True)
class PublishedBodyEntry:
    """One body-only finding from the latest published run of the PR (§3.1)."""

    finding_id: UUID
    finding_fingerprint: str | None
    file_path: str
    side: str
    rule_name: str | None
    line_start: int
    line_end: int | None
    occurrence_index: int
    anchor_code_hash: str | None
    title: str
    category: str
    severity: str


def normalize_claim(title: str) -> str:
    """Unicode-aware title normalization per INC §2.2."""
    return _CLAIM_SPLIT_RE.sub(" ", title.lower()).strip()


def normalize_anchor_code(lines: Sequence[str]) -> str:
    """Normalize EOLs and trailing spaces while preserving leading indentation (INC §2.3)."""
    cleaned = [line.replace("\r\n", "\n").replace("\r", "\n").rstrip() for line in lines]
    while cleaned and cleaned[0] == "":
        cleaned.pop(0)
    while cleaned and cleaned[-1] == "":
        cleaned.pop()
    return "\n".join(cleaned)


def _collect_hunk_lines(target: DiffFile, line_start: int, end: int) -> dict[int, str]:
    by_line: dict[int, str] = {}
    for hunk in target.hunks:
        for row in hunk.rows:
            if (
                row.kind in (RowKind.CONTEXT, RowKind.ADDED)
                and row.new_line is not None
                and line_start <= row.new_line <= end
            ):
                by_line[row.new_line] = row.text
    return by_line


def anchor_code_hash_from_hunks(
    diff_map: DiffMap, file_path: str, line_start: int, line_end: int | None
) -> str | None:
    """SHA-256 of ``[line_start, line_end]`` from DiffMap hunks; None if not fully covered."""
    end = line_end if line_end is not None else line_start
    if line_start < 1 or end < line_start:
        return None
    target = next((item for item in diff_map.files if item.new_path == file_path), None)
    if target is None or not target.hunks:
        return None
    by_line = _collect_hunk_lines(target, line_start, end)
    if len(by_line) != (end - line_start + 1):
        return None
    normalized = normalize_anchor_code([by_line[line] for line in range(line_start, end + 1)])
    return sha256(normalized.encode("utf-8")).hexdigest()


def compute_finding_fingerprint(
    *,
    file_path: str,
    side: str,
    category: str,
    rule_name: str | None,
    anchor_code_hash: str | None,
    normalized_claim: str,
    occurrence_index: int,
) -> str:
    """Deterministic line-independent SHA-256 fingerprint (INC §2.2)."""
    payload = {
        "anchor_code_hash": anchor_code_hash,
        "category": category,
        "file_path": file_path,
        "normalized_claim": normalized_claim,
        "occurrence_index": occurrence_index,
        "rule_name": rule_name or "",
        "side": side,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return sha256(canonical.encode("utf-8")).hexdigest()


def _base_key(
    *,
    file_path: str,
    side: str,
    category: str,
    rule_name: str | None,
    title: str,
    anchor_code_hash: str | None,
) -> BaseIdentityKey:
    return (file_path, side, category, rule_name or "", normalize_claim(title), anchor_code_hash)


def _registry_fingerprint(
    entry: PublishedInlineEntry | PublishedBodyEntry,
) -> str:
    if entry.finding_fingerprint is not None:
        return entry.finding_fingerprint
    return compute_finding_fingerprint(
        file_path=entry.file_path,
        side=entry.side,
        category=entry.category,
        rule_name=entry.rule_name,
        anchor_code_hash=entry.anchor_code_hash,
        normalized_claim=normalize_claim(entry.title),
        occurrence_index=entry.occurrence_index,
    )


def _candidate_line(item: ProcessedFinding) -> int:
    return item.finding.start_line or item.finding.line


def _candidate_range(item: ProcessedFinding) -> tuple[int, int | None]:
    if item.finding.start_line is not None:
        return item.finding.start_line, item.finding.line
    return item.finding.line, None


def _pair_group_occurrences(
    group: list[tuple[int, ProcessedFinding, str | None]],
    existing: list[PublishedInlineEntry | PublishedBodyEntry],
) -> dict[int, int]:
    ordered_candidates = sorted(group, key=lambda pair: (_candidate_line(pair[1]), pair[0]))
    ordered_existing = sorted(
        existing, key=lambda entry: (entry.line_start, entry.occurrence_index)
    )
    assigned: dict[int, int] = {}
    paired_count = min(len(ordered_candidates), len(ordered_existing))
    for i in range(paired_count):
        assigned[ordered_candidates[i][0]] = ordered_existing[i].occurrence_index
    next_index = max((entry.occurrence_index for entry in ordered_existing), default=-1) + 1
    for idx in range(paired_count, len(ordered_candidates)):
        assigned[ordered_candidates[idx][0]] = next_index
        next_index += 1
    return assigned


def _build_registry_maps(
    inline_comments: Sequence[PublishedInlineEntry],
    body_findings: Sequence[PublishedBodyEntry],
) -> tuple[
    dict[str, PublishedInlineEntry],
    dict[str, PublishedBodyEntry],
    dict[BaseIdentityKey, list[PublishedInlineEntry | PublishedBodyEntry]],
]:
    inline_by_fp: dict[str, PublishedInlineEntry] = {}
    by_base: dict[BaseIdentityKey, list[PublishedInlineEntry | PublishedBodyEntry]] = defaultdict(
        list
    )
    # Ordered newest-first (created_at DESC): keep the freshest record per fingerprint (§3.1).
    for entry in inline_comments:
        fp = _registry_fingerprint(entry)
        if fp not in inline_by_fp:
            inline_by_fp[fp] = entry
        if entry.thread_status in ACTIVE_SUPPRESSING_STATUSES:
            key = _base_key(
                file_path=entry.file_path,
                side=entry.side,
                category=entry.category,
                rule_name=entry.rule_name,
                title=entry.title,
                anchor_code_hash=entry.anchor_code_hash,
            )
            by_base[key].append(entry)
    body_by_fp: dict[str, PublishedBodyEntry] = {}
    for body_entry in body_findings:
        fp = _registry_fingerprint(body_entry)
        if fp not in body_by_fp:
            body_by_fp[fp] = body_entry
        key = _base_key(
            file_path=body_entry.file_path,
            side=body_entry.side,
            category=body_entry.category,
            rule_name=body_entry.rule_name,
            title=body_entry.title,
            anchor_code_hash=body_entry.anchor_code_hash,
        )
        by_base[key].append(body_entry)
    return inline_by_fp, body_by_fp, by_base


def _hash_candidates(
    candidates: Sequence[ProcessedFinding], diff_map: DiffMap
) -> tuple[list[str | None], dict[BaseIdentityKey, list[tuple[int, ProcessedFinding, str | None]]]]:
    groups: dict[BaseIdentityKey, list[tuple[int, ProcessedFinding, str | None]]] = defaultdict(
        list
    )
    hashes: list[str | None] = []
    for idx, item in enumerate(candidates):
        start, end = _candidate_range(item)
        code_hash = (
            anchor_code_hash_from_hunks(diff_map, item.finding.path, start, end)
            if item.bucket == "inline"
            else None
        )
        key = _base_key(
            file_path=item.finding.path,
            side="RIGHT",
            category=item.finding.category,
            rule_name=item.finding.rule_name,
            title=item.finding.title,
            anchor_code_hash=code_hash,
        )
        hashes.append(code_hash)
        groups[key].append((idx, item, code_hash))
    return hashes, groups


def _match_candidate(
    item: ProcessedFinding,
    *,
    code_hash: str | None,
    occurrence: int,
    inline_by_fp: dict[str, PublishedInlineEntry],
    body_by_fp: dict[str, PublishedBodyEntry],
) -> tuple[bool, ProcessedFinding]:
    fp = compute_finding_fingerprint(
        file_path=item.finding.path,
        side="RIGHT",
        category=item.finding.category,
        rule_name=item.finding.rule_name,
        anchor_code_hash=code_hash,
        normalized_claim=normalize_claim(item.finding.title),
        occurrence_index=occurrence,
    )
    matched_inline = inline_by_fp.get(fp)
    if matched_inline is not None and matched_inline.thread_status in ACTIVE_SUPPRESSING_STATUSES:
        return True, replace(
            item,
            bucket="suppressed",
            publication_action="suppressed_duplicate",
            finding_fingerprint=fp,
            anchor_code_hash=code_hash,
            occurrence_index=occurrence,
            linked_comment_id=matched_inline.comment_id,
        )
    if fp in body_by_fp:
        return True, replace(
            item,
            bucket="suppressed",
            publication_action="suppressed_duplicate",
            finding_fingerprint=fp,
            anchor_code_hash=code_hash,
            occurrence_index=occurrence,
            linked_comment_id=None,
        )
    return False, replace(
        item, finding_fingerprint=fp, anchor_code_hash=code_hash, occurrence_index=occurrence
    )


def dedup_cross_run(
    candidates: Sequence[ProcessedFinding],
    *,
    diff_map: DiffMap,
    prior_inline_comments: Sequence[PublishedInlineEntry] = (),
    prior_body_findings: Sequence[PublishedBodyEntry] = (),
) -> tuple[list[ProcessedFinding], list[ProcessedFinding]]:
    """Pass 6b: fingerprint every candidate and suppress matches against PR receipts.

    Returns ``(active_candidates, suppressed_candidates)``. ``RESOLVED_BY_BOT`` and
    ``NOT_FOUND`` inline threads never suppress re-publication (§3.2 rules 6 and 8).
    """
    inline_by_fp, body_by_fp, by_base = _build_registry_maps(
        prior_inline_comments, prior_body_findings
    )
    hashes, groups = _hash_candidates(candidates, diff_map)
    occurrences: dict[int, int] = {}
    for key, group in groups.items():
        occurrences.update(_pair_group_occurrences(group, by_base.get(key, [])))

    active: list[ProcessedFinding] = []
    suppressed: list[ProcessedFinding] = []
    for idx, item in enumerate(candidates):
        is_suppressed, updated = _match_candidate(
            item,
            code_hash=hashes[idx],
            occurrence=occurrences[idx],
            inline_by_fp=inline_by_fp,
            body_by_fp=body_by_fp,
        )
        (suppressed if is_suppressed else active).append(updated)
    return active, suppressed
