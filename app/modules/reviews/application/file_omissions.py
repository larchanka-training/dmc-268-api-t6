"""Immutable run-owned ``file_omissions`` projection (CVS §2.2, §9.2; SD §8.3; #236).

``DiffMap`` carries VCS facts only (``unsupported_path`` and ``identity_unresolved``).
This module computes the run's final per-file classification once policy masks,
built-in exclusions, proven empty/binary/too-large facts, and summary-only state are
known, without mutating ``DiffMap`` or its digest. Coverage and anchor-ignore checks
read this projection instead of re-interpreting raw flags independently.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import replace
from enum import StrEnum
from types import MappingProxyType
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, field_validator

from app.modules.reviews.application.diff_map import DiffFile, DiffMap, PatchState
from app.modules.reviews.application.get_run_diff import (
    DiffSnapshot,
    is_proven_empty_snapshot,
)
from app.modules.reviews.application.review_ignore import IgnoreResult
from app.modules.reviews.application.vcs_diff import VcsFile, is_empty_addition_candidate

OmissionClass = Literal["excluded", "technical", "incomplete"]


class FileOmissionReason(StrEnum):
    """Canonical per-file classification reason codes (CVS §9.2)."""

    UNSUPPORTED_PATH = "unsupported_path"
    IDENTITY_UNRESOLVED = "identity_unresolved"
    IGNORED_FILE = "ignored_file"
    GENERATED = "generated"
    EMPTY_FILE = "empty_file"
    BINARY = "binary"
    TOO_LARGE = "too_large"
    UNSUPPORTED_CHANGE = "unsupported_change"
    MISSING_PATCH = "missing_patch"
    TRUNCATED_PATCH = "truncated_patch"
    MALFORMED_PATCH = "malformed_patch"
    UNSUPPORTED_PATCH = "unsupported_patch"
    SUMMARY_ONLY = "summary_only"
    REVIEW_INPUT_INCOMPLETE = "review_input_incomplete"


OMISSION_CLASS_BY_REASON: Mapping[FileOmissionReason, OmissionClass] = MappingProxyType(
    {
        FileOmissionReason.UNSUPPORTED_PATH: "technical",
        FileOmissionReason.IDENTITY_UNRESOLVED: "technical",
        FileOmissionReason.IGNORED_FILE: "excluded",
        FileOmissionReason.GENERATED: "excluded",
        FileOmissionReason.EMPTY_FILE: "excluded",
        FileOmissionReason.BINARY: "excluded",
        FileOmissionReason.TOO_LARGE: "technical",
        FileOmissionReason.UNSUPPORTED_CHANGE: "technical",
        FileOmissionReason.MISSING_PATCH: "incomplete",
        FileOmissionReason.TRUNCATED_PATCH: "incomplete",
        FileOmissionReason.MALFORMED_PATCH: "incomplete",
        FileOmissionReason.UNSUPPORTED_PATCH: "incomplete",
        FileOmissionReason.SUMMARY_ONLY: "incomplete",
        FileOmissionReason.REVIEW_INPUT_INCOMPLETE: "incomplete",
    }
)

# Coverage schema codes for reasons whose CVS §9.2 wire name differs.
COVERAGE_CODE_BY_OMISSION_REASON: Mapping[FileOmissionReason, str] = MappingProxyType(
    {
        FileOmissionReason.IGNORED_FILE: "ignored",
        FileOmissionReason.TRUNCATED_PATCH: "patch_truncated",
        FileOmissionReason.MALFORMED_PATCH: "patch_malformed",
        FileOmissionReason.UNSUPPORTED_PATCH: "patch_unsupported",
    }
)

_PATCH_STATE_REASONS: Mapping[PatchState, FileOmissionReason] = MappingProxyType(
    {
        PatchState.TRUNCATED: FileOmissionReason.TRUNCATED_PATCH,
        PatchState.MALFORMED: FileOmissionReason.MALFORMED_PATCH,
        PatchState.UNSUPPORTED: FileOmissionReason.UNSUPPORTED_PATCH,
    }
)


def coverage_code_for_omission(reason: FileOmissionReason) -> str:
    """Map a canonical ``file_omissions`` reason to its ``RunCoverage`` code."""
    return COVERAGE_CODE_BY_OMISSION_REASON.get(reason, reason.value)


def _omission(reason: FileOmissionReason) -> FileOmission:
    return FileOmission.model_validate(
        {"reason": reason, "class": OMISSION_CLASS_BY_REASON[reason]}
    )


class FileOmission(BaseModel):
    """One immutable omission entry keyed by ``file_id`` (SD §8.3)."""

    model_config = ConfigDict(frozen=True, populate_by_name=True, extra="forbid")

    reason: FileOmissionReason
    classification: OmissionClass = Field(alias="class")


class RunDiffClassification(BaseModel):
    """Immutable run-owned classification of every omitted file in a diff snapshot."""

    model_config = ConfigDict(frozen=True, extra="forbid", arbitrary_types_allowed=True)

    run_id: str
    diff_snapshot_id: str
    file_omissions: Mapping[str, FileOmission]

    @field_validator("file_omissions", mode="before")
    @classmethod
    def _copy_omissions(cls, value: object) -> dict[str, FileOmission]:
        if isinstance(value, Mapping):
            return dict(value)
        raise ValueError("file_omissions must be a mapping")

    def model_post_init(self, __context: object) -> None:
        # Pydantic re-materializes Mapping fields as dict during validation; freeze after.
        object.__setattr__(self, "file_omissions", MappingProxyType(dict(self.file_omissions)))

    @field_serializer("file_omissions")
    def _serialize_omissions(self, value: Mapping[str, FileOmission]) -> dict[str, dict[str, str]]:
        return {
            file_id: item.model_dump(mode="json", by_alias=True)
            for file_id, item in sorted(value.items())
        }

    def to_wire(self) -> dict[str, dict[str, str]]:
        """Return a fresh deterministic JSON-ready mapping with ``reason`` and ``class``."""
        return self._serialize_omissions(self.file_omissions)


def snapshot_vcs_file(snapshot: DiffSnapshot) -> VcsFile:
    """Convert a durable ``DiffSnapshot`` back into a ``VcsFile`` without altering VCS facts."""
    patch = snapshot.patch
    if patch is not None and patch.startswith("diff --git "):
        hunk_start = patch.find("\n@@ ")
        if hunk_start < 0:
            hunk_start = patch.find("\n@@@ ")
        patch = None if hunk_start < 0 else patch[hunk_start + 1 :]
    return VcsFile(
        snapshot.filename,
        snapshot.status,
        snapshot.blob_sha,
        snapshot.previous_filename,
        snapshot.additions,
        snapshot.deletions,
        snapshot.changes,
        patch,
        unknown_line_counts=snapshot.unknown_line_counts,
    )


def empty_addition_candidate(snapshot: DiffSnapshot) -> bool:
    """Whether a snapshot is eligible for the #213 unconfirmed-empty-addition text."""
    if snapshot.unknown_line_counts:
        return False
    # DiffMap conversion strips no-hunk metadata, but such raw metadata is not
    # proof of an absent patch. Only the exact stored empty wrapper may be removed.
    empty_wrapper = (
        f"diff --git a/{snapshot.filename} b/{snapshot.filename}\n"
        f"--- a/{snapshot.filename}\n"
        f"+++ b/{snapshot.filename}\n"
    )
    patch = None if snapshot.patch == empty_wrapper else snapshot.patch
    return is_empty_addition_candidate(replace(snapshot_vcs_file(snapshot), patch=patch))


_SUBMODULE_OID = r"(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})"
_GITLINK_HEADER_RE = re.compile(
    r"(?m)^(?:new file mode 160000|deleted file mode 160000|old mode 160000|new mode 160000"
    r"|index [0-9a-fA-F]+\.\.[0-9a-fA-F]+ 160000)$"
)
_SUBPROJECT_MODIFIED_RE = re.compile(
    rf"^@@ -1(?:,1)? \+1(?:,1)? @@\n-Subproject commit {_SUBMODULE_OID}"
    rf"\n\+Subproject commit {_SUBMODULE_OID}$"
)
_SUBPROJECT_ADDED_RE = re.compile(rf"^@@ -0,0 \+1(?:,1)? @@\n\+Subproject commit {_SUBMODULE_OID}$")
_SUBPROJECT_REMOVED_RE = re.compile(
    rf"^@@ -1(?:,1)? \+0,0 @@\n-Subproject commit {_SUBMODULE_OID}$"
)


def _matches_subproject_hunk(snapshot: DiffSnapshot, hunk: str) -> bool:
    counts = (snapshot.additions, snapshot.deletions, snapshot.changes)
    if snapshot.status == "added":
        return counts == (1, 0, 1) and _SUBPROJECT_ADDED_RE.match(hunk) is not None
    if snapshot.status == "removed":
        return counts == (0, 1, 1) and _SUBPROJECT_REMOVED_RE.match(hunk) is not None
    return counts == (1, 1, 2) and _SUBPROJECT_MODIFIED_RE.match(hunk) is not None


def proven_submodule_change(snapshot: DiffSnapshot) -> bool:
    """Recognize gitlink/submodule updates across raw git headers and GitHub patches (#236)."""
    if snapshot.patch is None or snapshot.unknown_line_counts:
        return False
    patch = snapshot.patch.replace("\r\n", "\n").rstrip("\n")
    if patch.startswith("diff --git "):
        hunk_start = patch.find("\n@@ ")
        header = patch if hunk_start < 0 else patch[:hunk_start]
        if _GITLINK_HEADER_RE.search(header) is None:
            return False
        return hunk_start < 0 or _matches_subproject_hunk(snapshot, patch[hunk_start + 1 :])
    return _matches_subproject_hunk(snapshot, patch)


def proven_metadata_only(snapshot: DiffSnapshot) -> bool:
    """Recognize exact no-text metadata when a provider actually supplied it.

    A status and zero counters without these facts do not establish a pure move or
    mode-only change. GitHub's ordinary no-patch entries therefore stay incomplete.
    """
    if snapshot.additions != 0 or snapshot.deletions != 0 or snapshot.changes != 0:
        return False
    if snapshot.patch is None:
        return False
    if snapshot.status == "renamed" and snapshot.previous_filename is not None:
        expected = (
            f"diff --git a/{snapshot.previous_filename} b/{snapshot.filename}\n"
            "similarity index 100%\n"
            f"rename from {snapshot.previous_filename}\nrename to {snapshot.filename}"
        )
        return snapshot.patch.rstrip("\n") == expected
    if snapshot.status == "changed":
        prefix = f"diff --git a/{snapshot.filename} b/{snapshot.filename}\n"
        return snapshot.patch.rstrip("\n") in {
            prefix + "old mode 100644\nnew mode 100755",
            prefix + "old mode 100755\nnew mode 100644",
        }
    return False


def _excluded_omission(
    snapshot: DiffSnapshot, file: DiffFile, ignore: IgnoreResult | None
) -> FileOmissionReason | None:
    if ignore is not None and ignore.decision_for(file.file_id) is not None:
        return FileOmissionReason.IGNORED_FILE
    if (
        ignore is not None and file.file_id in ignore.builtin_file_ids
    ) or snapshot.omission_reason == "generated":
        return FileOmissionReason.GENERATED
    if is_proven_empty_snapshot(snapshot):
        return FileOmissionReason.EMPTY_FILE
    if snapshot.omission_reason == "binary" or file.patch_state is PatchState.BINARY:
        return FileOmissionReason.BINARY
    return None


def _non_excluded_omission(
    snapshot: DiffSnapshot, file: DiffFile, *, summary_only: bool
) -> FileOmissionReason | None:
    reason: FileOmissionReason | None = None
    if snapshot.omission_reason == "too_large":
        reason = FileOmissionReason.TOO_LARGE
    elif summary_only:
        reason = (
            FileOmissionReason.MISSING_PATCH
            if snapshot.omission_reason == "missing_patch"
            else FileOmissionReason.SUMMARY_ONLY
        )
    elif proven_metadata_only(snapshot) or proven_submodule_change(snapshot):
        reason = FileOmissionReason.UNSUPPORTED_CHANGE
    elif (patch_reason := _PATCH_STATE_REASONS.get(file.patch_state)) is not None:
        reason = patch_reason
    elif snapshot.review_patch is not None and (
        snapshot.review_patch != snapshot_vcs_file(snapshot).patch
    ):
        reason = FileOmissionReason.REVIEW_INPUT_INCOMPLETE
    return reason


def _is_reviewable_snapshot(snapshot: DiffSnapshot, file: DiffFile) -> bool:
    return (
        file.anchorable
        and snapshot.review_patch is not None
        and snapshot.omission_reason is None
        and snapshot.changes == snapshot.additions + snapshot.deletions > 0
    )


def classify_run_file(
    snapshot: DiffSnapshot,
    file: DiffFile,
    *,
    ignore: IgnoreResult | None,
    summary_only: bool,
) -> FileOmission | None:
    """Return the single final omission of ``file`` in CVS §2.2 order, or ``None`` if reviewed."""
    if file.omission_reason is not None:
        return _omission(FileOmissionReason(file.omission_reason.value))
    excluded = _excluded_omission(snapshot, file, ignore)
    if excluded is not None:
        return _omission(excluded)
    other = _non_excluded_omission(snapshot, file, summary_only=summary_only)
    if other is not None:
        return _omission(other)
    if _is_reviewable_snapshot(snapshot, file):
        return None
    return _omission(FileOmissionReason.MISSING_PATCH)


def classify_run_diff(
    snapshots: list[DiffSnapshot],
    diff_map: DiffMap,
    *,
    run_id: str = "",
    ignore: IgnoreResult | None = None,
) -> RunDiffClassification:
    """Build the immutable ``RunDiffClassification`` for a run's stored diff snapshot."""
    summary_only = any(snapshot.summary_only for snapshot in snapshots)
    omissions: dict[str, FileOmission] = {}
    for snapshot, file in zip(snapshots, diff_map.files, strict=True):
        entry = classify_run_file(snapshot, file, ignore=ignore, summary_only=summary_only)
        if entry is not None:
            omissions[file.file_id] = entry
    return RunDiffClassification(
        run_id=run_id,
        diff_snapshot_id=diff_map.digest,
        file_omissions=omissions,
    )
