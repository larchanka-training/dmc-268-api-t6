"""Findings diff map rebuilt from stored snapshots: the stored name and line numbers (#168).

After #229 the findings line check resolves anchors against a DiffMap rebuilt from the
stored ``code_change_diffs`` rows. The path comes from ``CodeChangeDiff.filename`` and the
hunks are split on LF only, so neither the ``diff --git`` header, a line separator inside an
added line, nor a bare ``rename to`` line in a hunk can rename the file or shift its line
numbers.
"""

from __future__ import annotations

import asyncio
from uuid import UUID

import pytest

from app.modules.reviews.application.diff_anchor import Anchor, AnchorRejection, resolve_anchor
from app.modules.reviews.application.diff_map import (
    ChangeType,
    DiffMap,
    DiffSide,
    PatchState,
    RowKind,
    VcsProviderName,
)
from app.modules.reviews.application.get_run_diff import DiffSnapshot, StoreDiffSnapshot
from app.modules.reviews.application.post_processing_diff_map import diff_map_from_snapshots

_PATH = "src/q b/r.py"


class _EchoRepository:
    """Hands back the snapshots as ``StoreDiffSnapshot`` normalized them."""

    async def store_diff_snapshots(
        self, run_id: UUID, code_change_id: UUID, head_sha: str, snapshots: list[DiffSnapshot]
    ) -> list[DiffSnapshot]:
        return snapshots


def _findings_diff_map(patch: str, *, additions: int) -> DiffMap:
    """The diff map the findings check rebuilds from the row ``StoreDiffSnapshot`` stored."""
    stored = asyncio.run(
        StoreDiffSnapshot(_EchoRepository()).execute(
            run_id=UUID(int=1),
            code_change_id=UUID(int=2),
            head_sha="a" * 40,
            files=[
                DiffSnapshot(
                    _PATH,
                    patch,
                    "d" * 40,
                    "modified",
                    additions=additions,
                    deletions=0,
                    changes=additions,
                )
            ],
        )
    )
    # The stored UI patch carries the header whose first " b/" cut gives a wrong name.
    assert stored[0].patch is not None
    assert stored[0].patch.startswith(f"diff --git a/{_PATH} b/{_PATH}\n")
    return diff_map_from_snapshots(
        repository_id=UUID(int=3),
        code_change_number=7,
        head_sha="a" * 40,
        base_sha="b" * 40,
        diff_old_sha=None,
        snapshots=stored,
    )


# Each separator ends a line for ``str.splitlines``, not for a unified diff.
@pytest.mark.parametrize(
    "added",
    [
        pytest.param("y\u2028rename to evil.py", id="line-separator"),
        pytest.param("y\x0crename to evil.py", id="form-feed"),
        pytest.param("y\x85rename to evil.py", id="next-line"),
    ],
)
def test_findings_diff_map_keeps_the_stored_name_and_unshifted_lines(added: str) -> None:
    diff_map = _findings_diff_map(f"@@ -1,2 +1,4 @@\n a\n+{added}\n+z\n b", additions=2)

    [file] = diff_map.files
    assert (file.old_path, file.new_path, file.change_type) == (_PATH, _PATH, ChangeType.MODIFIED)
    assert [
        (row.kind, row.old_line, row.new_line, row.text) for hunk in file.hunks for row in hunk.rows
    ] == [
        (RowKind.CONTEXT, 1, 1, "a"),
        (RowKind.ADDED, None, 2, added),
        (RowKind.ADDED, None, 3, "z"),
        (RowKind.CONTEXT, 2, 4, "b"),
    ]
    assert resolve_anchor(diff_map, path=_PATH, start_line=None, line=2) == Anchor(
        file.file_id, DiffSide.RIGHT, None, 2, file.hunks[0].hunk_id
    )


def test_findings_diff_map_keeps_the_stored_name_for_a_bare_rename_line_in_a_hunk() -> None:
    # Without the bare line the hunk is complete; with it the patch is malformed, not a rename.
    diff_map = _findings_diff_map("@@ -1,2 +1,3 @@\n a\n+y\nrename to evil.py\n b", additions=1)

    [file] = diff_map.files
    assert (file.old_path, file.new_path, file.patch_state) == (_PATH, _PATH, PatchState.MALFORMED)
    assert file.hunks == ()
    assert file.anchorable is False
    assert (
        resolve_anchor(diff_map, path=_PATH, start_line=None, line=2)
        == AnchorRejection.INCOMPLETE_DIFF
    )


@pytest.mark.parametrize(
    ("ignore_rules", "expected_reasons"),
    [
        pytest.param(
            "",
            ("file_count_mismatch", "unknown_line_counts"),
            id="mismatch-and-unignored-collapsed",
        ),
        pytest.param(
            "```review-ignore\nvendor/**\n```\n",
            ("file_count_mismatch",),
            id="mismatch-with-ignored-collapsed",
        ),
    ],
)
def test_build_resolve_and_diff_map_from_snapshots_preserve_digest(
    ignore_rules: str,
    expected_reasons: tuple[str, ...],
) -> None:
    import json

    from app.modules.reviews.application.diff_map import IncompleteReason, build_diff_map
    from app.modules.reviews.application.prompt_builder import PullRequestMeta
    from app.modules.reviews.application.review_ignore import (
        IgnoreMatcher,
        apply_ignore,
        parse_review_ignore,
        resolve_unknown_line_counts,
    )
    from app.modules.reviews.application.run_coverage import (
        CoverageStatus,
        project_run_coverage,
        read_context_coverage_pins,
        restore_context_coverage,
    )
    from app.modules.reviews.application.vcs_diff import PullRequestLocator, VcsFile, VcsPullRequest

    repo_id = UUID(int=3)
    head = "a" * 40
    base = "b" * 40
    old_sha = "c" * 40
    collapsed = VcsFile(
        "vendor/lib.go",
        "modified",
        "d" * 40,
        None,
        0,
        0,
        0,
        None,
        unknown_line_counts=True,
    )
    pull_request = VcsPullRequest(
        locator=PullRequestLocator(17, "group/repo", 7),
        head_sha=head,
        base_sha=base,
        meta=PullRequestMeta("MR", None, "dev", "feat", "main", (), 2, 0, 0, False, False),
    )
    initial = build_diff_map(
        pull_request,
        (collapsed,),
        provider=VcsProviderName.GITLAB,
        repository_id=repo_id,
        diff_old_sha=old_sha,
    )
    ignore = apply_ignore(IgnoreMatcher(parse_review_ignore(ignore_rules)), initial)
    resolved = resolve_unknown_line_counts(initial, ignore)
    expected_enum = tuple(IncompleteReason(item) for item in expected_reasons)
    assert resolved.incomplete_reasons == expected_enum

    snapshots = [
        DiffSnapshot(
            collapsed.filename,
            collapsed.patch,
            collapsed.blob_sha,
            collapsed.status,
            unknown_line_counts=True,
        )
    ]
    coverage = project_run_coverage(snapshots, resolved, ignore=ignore)
    request = {"head_sha": head}
    response = {
        "diff": {
            "digest": resolved.digest,
            "diff_old_sha": old_sha,
            "file_list_complete": resolved.file_list_complete,
            "incomplete_reasons": [r.value for r in resolved.incomplete_reasons],
        },
        "coverage": json.loads(json.dumps(coverage.to_json())),
    }

    pins = read_context_coverage_pins(request, response, head_sha=head)
    assert pins is not None
    assert pins.incomplete_reasons == expected_enum

    rebuilt = diff_map_from_snapshots(
        repository_id=repo_id,
        code_change_number=7,
        head_sha=head,
        base_sha=base,
        diff_old_sha=pins.diff_old_sha,
        snapshots=snapshots,
        provider=VcsProviderName.GITLAB,
        file_list_complete=pins.file_list_complete,
        incomplete_reasons=pins.incomplete_reasons,
    )
    assert rebuilt.incomplete_reasons == expected_enum
    assert rebuilt.digest == resolved.digest
    restored = restore_context_coverage(request, response, snapshots=snapshots, diff_map=rebuilt)
    assert restored.status is CoverageStatus.PARTIAL
    assert restored.file_list_complete is False


def test_legacy_unknown_line_counts_false_keeps_exact_digest() -> None:
    import json
    from hashlib import sha256

    snapshot = DiffSnapshot(
        "src/app.py",
        "@@ -1 +1 @@\n-old\n+new",
        "d" * 40,
        "modified",
        additions=1,
        deletions=1,
        changes=2,
        unknown_line_counts=False,
    )
    rebuilt = diff_map_from_snapshots(
        repository_id=UUID(int=3),
        code_change_number=7,
        head_sha="a" * 40,
        base_sha="b" * 40,
        diff_old_sha=None,
        snapshots=[snapshot],
        file_list_complete=True,
    )
    [file] = rebuilt.files
    expected_payload = {
        "schema_version": 1,
        "parser_version": "unified-hunks/v1",
        "provider": "github",
        "repository_id": str(UUID(int=3)),
        "code_change_number": 7,
        "policy_base_sha": "b" * 40,
        "head_sha": "a" * 40,
        "diff_old_sha": None,
        "file_list_complete": True,
        "incomplete_reasons": [],
        "files": [
            {
                "file_id": file.file_id,
                "old_path": "src/app.py",
                "new_path": "src/app.py",
                "provider_old_path": "src/app.py",
                "provider_new_path": "src/app.py",
                "change_type": "modified",
                "blob_sha": "d" * 40,
                "additions": 1,
                "deletions": 1,
                "patch_state": "complete",
                "patch_digest": file.patch_digest,
                "omission_reason": None,
            }
        ],
    }
    expected_digest = sha256(
        json.dumps(
            expected_payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("utf-8")
    ).hexdigest()
    assert rebuilt.digest == expected_digest
