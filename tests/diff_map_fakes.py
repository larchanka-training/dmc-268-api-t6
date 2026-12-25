"""Shared DiffMap and diff-anchor builders for review tests (#298)."""

from __future__ import annotations

from uuid import UUID

from app.modules.reviews.application.diff_map import (
    DiffMap,
    VcsProviderName,
    build_diff_map,
)
from app.modules.reviews.application.prompt_builder import FileStatus, PullRequestMeta
from app.modules.reviews.application.vcs_diff import PullRequestLocator, VcsFile, VcsPullRequest

_HEAD = "a" * 40
_BASE = "b" * 40
_MERGE_BASE = "c" * 40
_BLOB = "d" * 40
_REPOSITORY_ID = UUID("00000000-0000-0000-0000-000000000001")
_ANCHOR_PATCH = "@@ -3,3 +3,4 @@\n context\n-old\n+new\n+extra\n tail\n@@ -10 +20 @@\n-gone\n+added"


def diff_map_file(
    filename: str = "src/app.py",
    *,
    status: FileStatus = "modified",
    patch: str | None = "@@ -1 +1 @@\n-old\n+new",
    additions: int = 1,
    deletions: int = 1,
    previous_filename: str | None = None,
) -> VcsFile:
    """Build one ``VcsFile`` fixture for ``DiffMap`` tests."""
    return VcsFile(
        filename=filename,
        status=status,
        blob_sha=None if status == "removed" else _BLOB,
        previous_filename=previous_filename,
        additions=additions,
        deletions=deletions,
        changes=additions + deletions,
        patch=patch,
    )


def build_diff_map_fixture(
    *files: VcsFile,
    files_changed: int | None = None,
    head_sha: str = _HEAD,
) -> DiffMap:
    """Build a GitHub ``DiffMap`` fixture for unit tests."""
    pull_request = VcsPullRequest(
        locator=PullRequestLocator(17, "octo/repo", 7),
        head_sha=head_sha,
        base_sha=_BASE,
        meta=PullRequestMeta(
            title="Fix parser",
            description=None,
            author="octo",
            source_branch="feature",
            target_branch="main",
            labels=(),
            files_changed=len(files) if files_changed is None else files_changed,
            lines_added=0,
            lines_removed=0,
            is_draft=False,
            is_fork=False,
        ),
    )
    return build_diff_map(
        pull_request,
        files,
        provider=VcsProviderName.GITHUB,
        repository_id=_REPOSITORY_ID,
        diff_old_sha=_MERGE_BASE,
    )


def anchor_file(
    filename: str,
    *,
    status: FileStatus = "modified",
    patch: str | None = _ANCHOR_PATCH,
    additions: int = 3,
    deletions: int = 2,
    previous_filename: str | None = None,
) -> VcsFile:
    """Build one ``VcsFile`` fixture with a multi-hunk patch for anchor resolution tests."""
    return VcsFile(
        filename=filename,
        status=status,
        blob_sha=None if status == "removed" else _BLOB,
        previous_filename=previous_filename,
        additions=additions,
        deletions=deletions,
        changes=additions + deletions,
        patch=patch,
    )


def anchor_diff_map(*files: VcsFile) -> DiffMap:
    """Build a ``DiffMap`` fixture for anchor resolution and post-processing tests."""
    return build_diff_map_fixture(*files)
