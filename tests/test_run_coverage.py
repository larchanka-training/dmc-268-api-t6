"""Bounded run coverage follows durable evidence and effective policy decisions."""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.run_coverage import (
    restore_context_coverage,
    restore_run_coverage,
)
from app.modules.reviews.application.vcs_diff import is_generated_path
from tests.run_coverage_fakes import code_snapshot, coverage, coverage_inputs, empty_snapshot
from tests.vcs_facts import EMPTY_BLOB_SHA as _EMPTY


def test_reviewed_code_with_proven_empty_addition_has_complete_coverage() -> None:
    result = coverage([code_snapshot(), empty_snapshot()])

    assert result.status.value == "complete"
    assert result.reviewed_files == 1
    assert [(item.path, item.reason) for item in result.exclusions] == [
        ("pkg/__init__.py", "empty_file")
    ]
    assert result.reasons == ()


@pytest.mark.parametrize(
    ("snapshot", "reason"),
    [
        (
            DiffSnapshot("pkg/__init__.py", None, _EMPTY, "added", omission_reason="missing_patch"),
            "missing_patch",
        ),
        (DiffSnapshot("src/moved.py", None, "d" * 40, "renamed", "src/old.py"), "missing_patch"),
        (DiffSnapshot("src/run.sh", None, "d" * 40, "changed"), "missing_patch"),
        (
            DiffSnapshot(
                "assets/gone.png",
                None,
                None,
                "removed",
                deletions=1,
                changes=1,
                omission_reason="missing_patch",
            ),
            "missing_patch",
        ),
        (DiffSnapshot("assets/huge.png", None, "d" * 40, omission_reason="too_large"), "too_large"),
        (replace(code_snapshot(), additions=2, changes=3), "patch_truncated"),
        (replace(code_snapshot(), patch="@@ -1 +1 @@\n?invalid"), "patch_malformed"),
        (replace(code_snapshot(), summary_only=True), "summary_only"),
        (
            replace(code_snapshot(), review_patch="@@ -1 +1 @@\n-old\n+partial"),
            "review_input_incomplete",
        ),
        (replace(empty_snapshot(), additions=1), "missing_patch"),
    ],
)
def test_mixed_review_retains_named_coverage_blockers(snapshot: DiffSnapshot, reason: str) -> None:
    result = coverage([code_snapshot(), replace(snapshot, filename="other/" + snapshot.filename)])
    assert result.status.value == "partial"
    assert [item.reason for item in result.reasons] == [reason] * (
        2 if snapshot.summary_only else 1
    )
    if snapshot.summary_only:
        assert result.reviewed_files == 0


def test_effective_custom_ignore_precedes_missing_patch_and_tracks_both_rename_names() -> None:
    moved = DiffSnapshot(
        "src/moved.py", None, "d" * 40, "renamed", "private/old.py", omission_reason="missing_patch"
    )
    result = coverage([code_snapshot(), moved], rules="```review-ignore\nprivate/**\n```\n")
    assert result.status.value == "complete"
    assert [(item.path, item.reason) for item in result.exclusions] == [("src/moved.py", "ignored")]


def test_unresolved_identity_is_never_hidden_by_an_empty_or_binary_marker() -> None:
    empty = replace(empty_snapshot(), filename="../escape.py")
    binary = DiffSnapshot("assets/renamed.png", None, status="renamed", omission_reason="binary")
    result = coverage([code_snapshot(), empty, binary], rules="```review-ignore\n**\n```\n")
    assert result.status.value == "partial"
    assert [item.reason for item in result.reasons] == ["unsupported_path", "identity_unresolved"]
    assert all(item.path is None for item in result.reasons)


def test_incomplete_inventory_never_proves_an_excluded_only_change() -> None:
    result = coverage([empty_snapshot()], expected=2)
    assert result.status.value == "partial"
    assert [item.reason for item in result.reasons] == ["diff_inventory_incomplete"]


def test_binary_generated_and_empty_only_have_no_reviewed_text() -> None:
    result = coverage(
        [
            empty_snapshot(),
            DiffSnapshot("assets/a.png", None, omission_reason="binary"),
            DiffSnapshot("generated/custom.py", None, omission_reason="generated"),
        ]
    )
    assert result.status.value == "none"
    assert result.reviewed_files == 0
    assert [item.reason for item in result.exclusions] == ["empty_file", "binary", "generated"]


def test_proven_metadata_only_rename_is_technical_while_absence_is_incomplete() -> None:
    moved = DiffSnapshot(
        "new.py",
        "diff --git a/old.py b/new.py\n"
        "similarity index 100%\nrename from old.py\nrename to new.py\n",
        status="renamed",
        previous_filename="old.py",
    )
    result = coverage([moved])
    assert result.status.value == "none"
    assert [item.reason for item in result.reasons] == ["unsupported_change"]
    assert coverage([replace(moved, patch=None)]).status.value == "partial"


def test_proven_mode_only_change_and_too_large_are_technical_no_text_routes() -> None:
    mode = DiffSnapshot(
        "run.sh",
        "diff --git a/run.sh b/run.sh\nold mode 100644\nnew mode 100755\n",
        status="changed",
    )
    result = coverage([mode, DiffSnapshot("large.txt", None, omission_reason="too_large")])
    assert result.status.value == "none"
    assert [item.reason for item in result.reasons] == ["unsupported_change", "too_large"]


def test_independent_nul_binary_proof_precedes_size_without_guessing_from_suffix() -> None:
    binary = DiffSnapshot("assets/no_extension", "\x00", changes=20001, omission_reason="too_large")
    result = coverage([code_snapshot(), binary])
    assert result.status.value == "complete"
    assert [item.reason for item in result.exclusions] == ["binary"]


def test_compact_coverage_bounds_paths_but_retains_exact_counts() -> None:
    missing = [DiffSnapshot(f"missing/{number}.py", None) for number in range(25)]
    result = coverage([code_snapshot(), *missing]).to_json()
    assert len(result["reasons"]) == 20
    assert result["reason_counts"] == {"missing_patch": 25}
    assert result["total_files"] == 26


def test_summary_only_rows_restore_the_coverage_recorded_after_the_mark() -> None:
    raw = code_snapshot()
    stored = replace(
        raw,
        review_patch=raw.patch,
        patch=(
            f"diff --git a/{raw.filename} b/{raw.filename}\n"
            f"--- a/{raw.filename}\n"
            f"+++ b/{raw.filename}\n"
            f"{raw.patch}"
        ),
    )
    ignored = DiffSnapshot(
        "generated/notes.py",
        "@@ -1 +1 @@\n-a\n+b",
        "e" * 40,
        additions=1,
        deletions=1,
        changes=2,
    )
    rules = "```review-ignore\ngenerated/**\n```\n"
    # The stop flags the code row and leaves the masked row: no model patch, no omission.
    marked = [replace(stored, summary_only=True, review_patch=None), ignored]
    saved, diff = coverage_inputs(marked, expected=3, rules=rules)

    restored = restore_context_coverage(
        {"head_sha": "a" * 40},
        {
            "status": "summary_only",
            "reason": "diff_inventory_incomplete",
            "coverage": saved.to_json(),
            "diff": {"digest": diff.digest, "diff_old_sha": "c" * 40},
        },
        snapshots=marked,
        diff_map=diff,
    )

    assert restored is not None
    assert restored.status.value == "partial"
    assert restored.reviewed_files == 0
    assert restored.reason_counts == {"diff_inventory_incomplete": 1, "summary_only": 1}
    assert restored.exclusion_counts == {"ignored": 1}
    assert ignored.summary_only is False and marked[1].summary_only is False


def test_durable_classification_digest_changes_without_altering_raw_diff_identity() -> None:
    proven = coverage([code_snapshot(), empty_snapshot()])
    unproven = coverage(
        [code_snapshot(), replace(empty_snapshot(), omission_reason="missing_patch")]
    )
    assert proven.diff_digest == unproven.diff_digest
    assert proven.snapshot_digest != unproven.snapshot_digest
    assert proven.status.value == "complete"
    assert unproven.status.value == "partial"


def test_collapsed_unknown_line_counts_resolves_under_matching_review_ignore() -> None:
    collapsed = DiffSnapshot(
        "vendor/lib.go",
        None,
        None,
        "modified",
        omission_reason="missing_patch",
        unknown_line_counts=True,
    )
    snapshots = [code_snapshot(), collapsed]
    saved, diff = coverage_inputs(snapshots, expected=2, rules="```review-ignore\nvendor/**\n```\n")
    assert diff.file_list_complete is True
    assert saved.status.value == "complete"

    restored = restore_context_coverage(
        {"head_sha": "a" * 40},
        {
            "status": "context",
            "reason": None,
            "coverage": saved.to_json(),
            "diff": {"digest": diff.digest, "diff_old_sha": "c" * 40},
        },
        snapshots=snapshots,
        diff_map=diff,
    )
    assert restored is not None
    assert restored.status.value == "complete"
    assert restored.file_list_complete is True
    assert restored.reviewed_files == 1
    assert restored.exclusion_counts == {"ignored": 1}
    assert [(item.path, item.reason) for item in saved.exclusions] == [("vendor/lib.go", "ignored")]


def test_collapsed_unknown_line_counts_stays_incomplete_without_matching_ignore() -> None:
    collapsed = DiffSnapshot(
        "vendor/lib.go",
        None,
        None,
        "modified",
        omission_reason="missing_patch",
        unknown_line_counts=True,
    )
    snapshots = [code_snapshot(), collapsed]
    saved, diff = coverage_inputs(snapshots, expected=2, rules="```review-ignore\nother/**\n```\n")
    assert diff.file_list_complete is False
    assert saved.status.value == "partial"

    stored = [replace(code_snapshot(), summary_only=True, review_patch=None), collapsed]
    saved, diff = coverage_inputs(stored, expected=2, rules="```review-ignore\nother/**\n```\n")
    restored = restore_context_coverage(
        {"head_sha": "a" * 40},
        {
            "status": "summary_only",
            "reason": "diff_inventory_incomplete",
            "coverage": saved.to_json(),
            "diff": {"digest": diff.digest, "diff_old_sha": "c" * 40},
        },
        snapshots=stored,
        diff_map=diff,
    )
    assert restored is not None
    assert restored.status.value == "partial"
    assert restored.file_list_complete is False
    assert restored.reviewed_files == 0
    assert restored.reason_counts == {
        "diff_inventory_incomplete": 1,
        "missing_patch": 1,
        "summary_only": 1,
    }


def test_builtin_generated_and_renamed_out_files_restore_as_generated_not_ignored() -> None:
    lock = DiffSnapshot(
        "pnpm-lock.yaml",
        "@@ -1 +1 @@\n-old\n+new",
        "e" * 40,
        additions=1,
        deletions=1,
        changes=2,
    )
    renamed_out = DiffSnapshot(
        "src/moved.ts",
        "@@ -1 +1 @@\n-old\n+new",
        "f" * 40,
        status="renamed",
        previous_filename="dist/old.ts",
        additions=1,
        deletions=1,
        changes=2,
    )
    snapshots = [code_snapshot(), lock, renamed_out]
    saved, diff = coverage_inputs(snapshots, builtin_excluded=is_generated_path)
    assert saved.status.value == "complete"
    assert saved.reviewed_files == 1
    assert saved.exclusion_counts == {"generated": 2}

    restored = restore_context_coverage(
        {"head_sha": "a" * 40},
        {
            "status": "context",
            "reason": None,
            "coverage": saved.to_json(),
            "diff": {"digest": diff.digest, "diff_old_sha": "c" * 40},
        },
        snapshots=snapshots,
        diff_map=diff,
    )
    assert restored is not None
    assert restored.exclusion_counts == {"generated": 2}

    spoofed = coverage([code_snapshot(), empty_snapshot()]).to_json()
    spoofed["exclusion_counts"] = {"generated": 1}
    spoofed["exclusions"] = [
        {"path": "pkg/__init__.py", "reason": "generated", "change_type": "added"}
    ]
    _, plain_diff = coverage_inputs([code_snapshot(), empty_snapshot()])
    assert (
        restore_run_coverage(
            spoofed, snapshots=[code_snapshot(), empty_snapshot()], diff_map=plain_diff
        )
        is None
    )
