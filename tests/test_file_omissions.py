"""Immutable run-owned ``file_omissions`` projection and early-exit persistence (#236)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from uuid import UUID

import pytest

from app.modules.reviews.application.diff_map import (
    DiffMap,
    DiffOmissionReason,
    VcsProviderName,
    build_diff_map,
)
from app.modules.reviews.application.file_omissions import (
    FileOmission,
    FileOmissionReason,
    classify_run_diff,
)
from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.process_run import RunVcsInput
from app.modules.reviews.application.prompt_builder import PullRequestMeta
from app.modules.reviews.application.review_context import (
    BuildReviewContext,
    NoReviewableText,
    SummaryOnlyReview,
)
from app.modules.reviews.application.review_context_stage import vcs_file_from_snapshot
from app.modules.reviews.application.review_ignore import (
    IgnoreMatcher,
    apply_ignore,
    parse_review_ignore,
)
from app.modules.reviews.application.run_coverage import project_run_coverage
from app.modules.reviews.application.run_failures import RunSkipped
from app.modules.reviews.application.run_trace import REDACTED_STEP_ERROR_MESSAGE
from app.modules.reviews.application.vcs_diff import PullRequestLocator, VcsPullRequest
from tests.review_context_stage_support import _stored
from tests.run_coverage_fakes import code_snapshot, empty_snapshot
from tests.test_coverage_none_classification import unsupported_path
from tests.test_coverage_none_route import Builder, Rag
from tests.test_review_context_stage import Payloads, Trace, Vcs
from tests.test_review_context_stage import _stage as _context_stage
from tests.test_review_path import _store

RUN_ID = UUID(int=236)
REPO_ID = UUID(int=237)
HEAD = "a" * 40
BASE = "b" * 40
MERGE_BASE = "c" * 40


def _diff_map(snapshots: list[DiffSnapshot]) -> DiffMap:
    pr = VcsPullRequest(
        locator=PullRequestLocator(17, "octo/repo", 7),
        head_sha=HEAD,
        base_sha=BASE,
        meta=PullRequestMeta(
            title="t",
            description=None,
            author="octo",
            source_branch="f",
            target_branch="main",
            labels=(),
            files_changed=len(snapshots),
            lines_added=0,
            lines_removed=0,
            is_draft=False,
            is_fork=False,
        ),
    )
    return build_diff_map(
        pr,
        tuple(vcs_file_from_snapshot(item) for item in snapshots),
        provider=VcsProviderName.GITHUB,
        repository_id=REPO_ID,
        diff_old_sha=MERGE_BASE,
    )


def test_file_omissions_covers_every_omitted_file_and_skips_reviewed_files() -> None:
    reviewed = code_snapshot()
    ignored_snap = DiffSnapshot(
        "generated/ignored.py",
        _stored("generated/ignored.py", "@@ -1 +1 @@\n-a\n+b"),
        "1" * 40,
        "modified",
        None,
        1,
        1,
        2,
        review_patch="@@ -1 +1 @@\n-a\n+b",
    )
    binary_snap = DiffSnapshot("assets/logo.png", None, "2" * 40, omission_reason="binary")
    empty_snap = empty_snapshot()
    bad_path_snap = unsupported_path()
    meta_rename = DiffSnapshot(
        "new.py",
        "diff --git a/old.py b/new.py\nsimilarity index 100%\nrename from old.py\nrename to new.py",
        status="renamed",
        previous_filename="old.py",
    )
    too_large_snap = DiffSnapshot(
        "huge.py", None, "3" * 40, additions=25_000, changes=25_000, omission_reason="too_large"
    )
    missing_snap = DiffSnapshot("lost.py", None, "4" * 40, omission_reason="missing_patch")
    snapshots = [
        reviewed,
        ignored_snap,
        binary_snap,
        empty_snap,
        bad_path_snap,
        meta_rename,
        too_large_snap,
        missing_snap,
    ]
    diff_map = _diff_map(snapshots)
    matcher = IgnoreMatcher(parse_review_ignore("```review-ignore\ngenerated/**\n```\n"))
    ignore = apply_ignore(matcher, diff_map)

    classification = classify_run_diff(snapshots, diff_map, run_id=str(RUN_ID), ignore=ignore)
    ids = [file.file_id for file in diff_map.files]

    assert ids[0] not in classification.file_omissions
    assert classification.to_wire() == {
        ids[1]: {"reason": "ignored_file", "class": "excluded"},
        ids[2]: {"reason": "binary", "class": "excluded"},
        ids[3]: {"reason": "empty_file", "class": "excluded"},
        ids[4]: {"reason": "unsupported_path", "class": "technical"},
        ids[5]: {"reason": "unsupported_change", "class": "technical"},
        ids[6]: {"reason": "too_large", "class": "technical"},
        ids[7]: {"reason": "missing_patch", "class": "incomplete"},
    }
    # DiffMap carries only VCS-level facts; ignore/binary/empty never leak into it.
    assert diff_map.files[1].omission_reason is None
    assert diff_map.files[2].omission_reason is None
    assert diff_map.files[3].omission_reason is None
    assert diff_map.files[4].omission_reason is DiffOmissionReason.UNSUPPORTED_PATH

    coverage = project_run_coverage(
        snapshots, diff_map, ignore=ignore, snapshot_path=True, classification=classification
    )
    assert coverage.reviewed_files == 1
    assert coverage.exclusion_counts == {"ignored": 1, "binary": 1, "empty_file": 1}
    assert coverage.reason_counts == {
        "unsupported_path": 1,
        "unsupported_change": 1,
        "too_large": 1,
        "missing_patch": 1,
    }


def test_file_omissions_is_immutable_and_independent_of_later_policy_changes() -> None:
    snap = DiffSnapshot(
        "src/app.py",
        _stored("src/app.py", "@@ -1 +1 @@\n-a\n+b"),
        "1" * 40,
        "modified",
        None,
        1,
        1,
        2,
        review_patch="@@ -1 +1 @@\n-a\n+b",
    )
    diff_map = _diff_map([snap])
    original_digest = diff_map.digest
    file_id = diff_map.files[0].file_id

    first_matcher = IgnoreMatcher(parse_review_ignore("```review-ignore\nsrc/**\n```\n"))
    first_ignore = apply_ignore(first_matcher, diff_map)
    classification = classify_run_diff([snap], diff_map, run_id=str(RUN_ID), ignore=first_ignore)

    # Re-evaluating ignore with a different policy neither mutates DiffMap nor prior projection.
    second_matcher = IgnoreMatcher(parse_review_ignore(""))
    _ = apply_ignore(second_matcher, diff_map)

    assert diff_map.digest == original_digest
    assert classification.file_omissions[file_id] == FileOmission.model_validate(
        {"reason": FileOmissionReason.IGNORED_FILE, "class": "excluded"}
    )
    assert classification.file_omissions[file_id].classification == "excluded"
    with pytest.raises(TypeError):
        classification.file_omissions[file_id] = FileOmission.model_validate(  # type: ignore[index]
            {"reason": FileOmissionReason.BINARY, "class": "excluded"}
        )


def test_file_omissions_saved_before_skipped_summary_only_and_none_exits() -> None:
    # 1. skipped / no_changes
    trace, payloads = Trace(), Payloads()
    stage = _context_stage(
        trace,
        store=_store("v4"),
        empty=True,
        vcs=Vcs(files_changed=0),
        context_builder=Builder(),
        rag=Rag(),
        payloads=payloads,
    )
    with pytest.raises(RunSkipped, match="no_changes"):
        asyncio.run(stage.run(RUN_ID))
    assert [resp for name, _, resp in trace.steps if name == "context.build"] == [
        {
            "status": "no_changes",
            "reason": "no_changes",
            "diff": {"digest": None, "files": 0},
            "ignored_files": 0,
            "blocks": [],
            "file_omissions": {},
        }
    ]

    # 2. skipped / all_changes_ignored
    binary_only = [DiffSnapshot("assets/pic.png", None, "2" * 40, omission_reason="binary")]
    trace, payloads = Trace(), Payloads()
    stage = _context_stage(
        trace,
        store=_store("v4"),
        snapshots=binary_only,
        vcs=Vcs(files_changed=1),
        context_builder=Builder(),
        rag=Rag(),
        payloads=payloads,
    )
    with pytest.raises(RunSkipped, match="all_changes_ignored"):
        asyncio.run(stage.run(RUN_ID))
    [skipped_resp] = [resp for name, _, resp in trace.steps if name == "context.build"]
    assert list(skipped_resp["file_omissions"].values()) == [
        {"reason": "binary", "class": "excluded"}
    ]

    # 3. summary-only (over MAX_DIFF_LINES)
    huge = DiffSnapshot(
        "src/big.py",
        _stored("src/big.py", "@@ -1 +1 @@\n-a\n+b"),
        "5" * 40,
        "modified",
        None,
        3_001,
        0,
        3_001,
        review_patch="@@ -1 +1 @@\n-a\n+b",
    )
    trace, payloads = Trace(), Payloads()
    stage = _context_stage(
        trace,
        store=_store("v4"),
        snapshots=[huge],
        vcs=Vcs(files_changed=1),
        context_builder=Builder(),
        rag=Rag(),
        payloads=payloads,
    )
    with pytest.raises(SummaryOnlyReview):
        asyncio.run(stage.run(RUN_ID))
    [summary_resp] = [resp for name, _, resp in trace.steps if name == "context.build"]
    assert summary_resp["summary_only_stop"] is True
    assert list(summary_resp["file_omissions"].values()) == [
        {"reason": "summary_only", "class": "incomplete"}
    ]
    assert payloads.rows[0][1]["file_omissions"] == summary_resp["file_omissions"]

    # 4. coverage none (technical-only)
    tech_only = [unsupported_path(), replace(empty_snapshot())]
    trace, payloads = Trace(), Payloads()
    stage = _context_stage(
        trace,
        store=_store("v4"),
        snapshots=tech_only,
        vcs=Vcs(files_changed=2),
        context_builder=Builder(),
        rag=Rag(),
        payloads=payloads,
    )
    with pytest.raises(NoReviewableText):
        asyncio.run(stage.run(RUN_ID))
    [none_resp] = [resp for name, _, resp in trace.steps if name == "context.build"]
    assert sorted(
        (entry["reason"], entry["class"]) for entry in none_resp["file_omissions"].values()
    ) == [
        ("empty_file", "excluded"),
        ("unsupported_path", "technical"),
    ]
    assert payloads.rows[0][1]["file_omissions"] == none_resp["file_omissions"]


def test_file_omissions_saved_when_optional_context_build_fails() -> None:
    def failing_builder(_run: RunVcsInput) -> BuildReviewContext:
        raise RuntimeError("context builder boom")

    snapshots = [
        code_snapshot(),
        DiffSnapshot("assets/logo.png", None, "2" * 40, omission_reason="binary"),
    ]
    trace, payloads = Trace(), Payloads()
    stage = _context_stage(
        trace,
        store=_store("v4"),
        snapshots=snapshots,
        vcs=Vcs(files_changed=2),
        context_builder=failing_builder,
        rag=Rag(),
        payloads=payloads,
    )

    result = asyncio.run(stage.run(RUN_ID))

    assert result is None
    [failed_resp] = [resp for name, _, resp in trace.steps if name == "context.build"]
    assert failed_resp["error"] == {
        "type": "RuntimeError",
        "message": REDACTED_STEP_ERROR_MESSAGE,
    }
    assert list(failed_resp["file_omissions"].values()) == [
        {"reason": "binary", "class": "excluded"}
    ]


@pytest.mark.parametrize(
    ("status", "patch", "blob_sha", "additions", "deletions", "changes", "expect_omitted"),
    [
        (
            "modified",
            f"@@ -1 +1 @@\n-Subproject commit {'1' * 40}\n+Subproject commit {'2' * 40}",
            "2" * 40,
            1,
            1,
            2,
            True,
        ),
        (
            "added",
            f"@@ -0,0 +1 @@\n+Subproject commit {'2' * 40}",
            "2" * 40,
            1,
            0,
            1,
            True,
        ),
        (
            "removed",
            f"@@ -1 +0,0 @@\n-Subproject commit {'1' * 40}",
            "1" * 40,
            0,
            1,
            1,
            True,
        ),
        (
            "modified",
            f"@@ -1 +1 @@\n-Subproject commit {'1' * 40}\n+Subproject commit {'2' * 40}",
            "9" * 40,
            1,
            1,
            2,
            False,
        ),
        (
            "modified",
            (
                "diff --git a/vendor/lib b/vendor/lib\n"
                "index 1111111..2222222 160000\n"
                "--- a/vendor/lib\n+++ b/vendor/lib\n"
                f"@@ -1 +1 @@\n-Subproject commit {'1' * 40}\n+Subproject commit {'2' * 40}"
            ),
            "2" * 40,
            1,
            1,
            2,
            True,
        ),
        (
            "added",
            "diff --git a/vendor/lib b/vendor/lib\nnew file mode 160000\nindex 0000000..2222222",
            "2" * 40,
            0,
            0,
            0,
            True,
        ),
        (
            "modified",
            (
                "diff --git a/notes.txt b/notes.txt\n"
                "index 1111111..2222222 100644\n"
                "--- a/notes.txt\n+++ b/notes.txt\n"
                f"@@ -1 +1 @@\n-Subproject commit {'1' * 40}\n+Subproject commit {'2' * 40}"
            ),
            "2" * 40,
            1,
            1,
            2,
            False,
        ),
    ],
    ids=[
        "github-modified-submodule",
        "github-added-submodule",
        "github-removed-submodule",
        "regular-file-matching-text-different-blob-sha",
        "git-header-160000-modified",
        "git-header-160000-no-hunk",
        "regular-file-100644-not-submodule",
    ],
)
def test_submodule_gitlink_classifies_as_unsupported_change_and_not_reviewed(
    status: str,
    patch: str,
    blob_sha: str,
    additions: int,
    deletions: int,
    changes: int,
    expect_omitted: bool,
) -> None:
    """Gitlink/submodule updates after StoreDiffSnapshot normalize to unsupported_change."""
    from app.modules.reviews.application.get_run_diff import _normalize_snapshot

    raw = DiffSnapshot(
        "vendor/lib",
        patch,
        blob_sha,
        status,  # type: ignore[arg-type]
        None,
        additions,
        deletions,
        changes,
    )
    snap = _normalize_snapshot(raw)
    diff_map = _diff_map([snap])
    classification = classify_run_diff([snap], diff_map, run_id=str(RUN_ID))
    coverage = project_run_coverage([snap], diff_map)

    if expect_omitted:
        assert list(classification.to_wire().values()) == [
            {"reason": "unsupported_change", "class": "technical"}
        ]
        assert coverage.reviewed_files == 0
        assert [item.reason for item in coverage.reasons] == ["unsupported_change"]
    else:
        assert classification.to_wire() == {}
        assert coverage.reviewed_files == 1


def test_combined_diff_header_classifies_as_unsupported_patch() -> None:
    """A combined-diff ``@@@`` patch classifies as unsupported_patch/incomplete (#236)."""
    patch = "@@@ -1,1 -1,1 +1,1 @@@\n -a\n +b"
    snap = DiffSnapshot(
        "merge.py",
        _stored("merge.py", patch),
        "5" * 40,
        "modified",
        None,
        1,
        1,
        2,
        review_patch=patch,
    )
    diff_map = _diff_map([snap])
    classification = classify_run_diff([snap], diff_map, run_id=str(RUN_ID))
    coverage = project_run_coverage([snap], diff_map)

    assert list(classification.to_wire().values()) == [
        {"reason": "unsupported_patch", "class": "incomplete"}
    ]
    assert coverage.reviewed_files == 0
    assert [item.reason for item in coverage.reasons] == ["patch_unsupported"]
