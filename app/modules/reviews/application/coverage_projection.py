"""Projecting durable VCS snapshots and DiffMap files into RunCoverage (#213, #236, #392)."""

from __future__ import annotations

import json
from dataclasses import asdict
from hashlib import sha256

from app.modules.reviews.application.coverage_model import RunCoverage
from app.modules.reviews.application.coverage_schema import (
    TECHNICAL_REASON_CODES,
    CoverageItem,
    CoverageStatus,
)
from app.modules.reviews.application.diff_map import DiffMap
from app.modules.reviews.application.file_omissions import (
    FileOmissionReason,
    RunDiffClassification,
    classify_run_diff,
    coverage_code_for_omission,
    empty_addition_candidate,
    proven_metadata_only,
    snapshot_vcs_file,
)
from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.review_ignore import IgnoreResult
from app.modules.reviews.application.vcs_diff import is_generated_path

__all__ = [
    "builtin_generated_capacity",
    "empty_addition_candidate",
    "exclusion_capacity_exceeded",
    "project_run_coverage_with_digest",
    "snapshot_coverage_digest",
    "snapshot_vcs_file",
]

# Keep the private alias available for any internal tests importing it from here.
_proven_metadata_only = proven_metadata_only

# The technical skips of a legacy (<= v3) run. It still calls the model for an unsupported
# path or an unresolved identity, so these stay incompleteness there (#130 F5, TL-Q3).
_LEGACY_TECHNICAL_REASON_CODES = frozenset({"too_large", "unsupported_change"})
_PRIVATE_PATH_REASONS = frozenset(
    {FileOmissionReason.UNSUPPORTED_PATH, FileOmissionReason.IDENTITY_UNRESOLVED}
)


def snapshot_coverage_digest(snapshots: list[DiffSnapshot]) -> str:
    """Tie effective-policy classification to the exact durable model/VCS inputs."""
    entries = []
    for item in snapshots:
        entry = asdict(item)
        if not item.unknown_line_counts:
            entry.pop("unknown_line_counts", None)
        entries.append(entry)
    payload = json.dumps(
        entries,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    return sha256(payload.encode("utf-8")).hexdigest()


def project_run_coverage_with_digest(
    snapshots: list[DiffSnapshot],
    diff_map: DiffMap,
    *,
    snapshot_digest: str,
    ignore: IgnoreResult | None = None,
    snapshot_path: bool = False,
    classification: RunDiffClassification | None = None,
) -> RunCoverage:
    """Classify every stored file from ``file_omissions`` under a precomputed digest.

    Public facade entry points live exclusively in ``run_coverage.py`` and supply
    ``snapshot_coverage_digest(snapshots)`` so callers share one seam.

    ``snapshot_path``: the run takes the snapshot path, which ends a change of technical
    skips only without a model call, so an unsupported path and an unresolved identity
    count as technical skips (CVS §2.2). A legacy run keeps them incomplete.
    """
    resolved = (
        classification
        if classification is not None
        else classify_run_diff(snapshots, diff_map, ignore=ignore)
    )
    reasons: list[CoverageItem] = []
    exclusions: list[CoverageItem] = []
    reviewed = 0
    reviewable_paths: set[str] = set()
    if not diff_map.file_list_complete:
        reasons.append(CoverageItem(None, "diff_inventory_incomplete"))
    for snapshot, file in zip(snapshots, diff_map.files, strict=True):
        path = file.new_path or file.old_path
        omission = resolved.file_omissions.get(file.file_id)
        if omission is None:
            reviewed += 1
            if path is not None:
                reviewable_paths.add(path)
            continue
        code = coverage_code_for_omission(omission.reason)
        if omission.classification == "excluded":
            exclusions.append(CoverageItem(path, code, file.change_type.value))
            continue
        item_path = None if omission.reason in _PRIVATE_PATH_REASONS else path
        qualified = omission.reason is FileOmissionReason.MISSING_PATCH and (
            empty_addition_candidate(snapshot)
        )
        reasons.append(CoverageItem(item_path, code, file.change_type.value, qualified))
    technical = TECHNICAL_REASON_CODES if snapshot_path else _LEGACY_TECHNICAL_REASON_CODES
    incomplete = any(item.reason not in technical for item in reasons)
    status = (
        CoverageStatus.PARTIAL
        if incomplete or (reviewed and reasons)
        else (CoverageStatus.COMPLETE if reviewed else CoverageStatus.NONE)
    )
    return RunCoverage(
        status,
        reviewed,
        tuple(exclusions),
        tuple(reasons),
        diff_map.head_sha,
        diff_map.digest,
        snapshot_digest,
        len(snapshots),
        diff_map.file_list_complete,
        durable_reviewable_paths=frozenset(reviewable_paths),
    )


def exclusion_capacity_exceeded(
    exclusions: dict[str, int],
    available: RunCoverage,
    snapshots: list[DiffSnapshot],
    diff_map: DiffMap,
) -> bool:
    """Reject saved exclusions exceeding durable capacity plus built-in generated paths."""
    generated_extra = builtin_generated_capacity(snapshots, diff_map)
    return any(
        count
        > available.exclusion_counts.get(reason, 0)
        + (generated_extra if reason == "generated" else 0)
        for reason, count in exclusions.items()
        if reason != "ignored"
    )


def builtin_generated_capacity(snapshots: list[DiffSnapshot], diff_map: DiffMap) -> int:
    """Count snapshots whose durable paths trigger built-in generated exclusion."""
    return sum(
        1
        for snapshot, file in zip(snapshots, diff_map.files, strict=True)
        if file.omission_reason is None
        and snapshot.omission_reason != "generated"
        and any(
            is_generated_path(name) for name in (file.old_path, file.new_path) if name is not None
        )
    )
