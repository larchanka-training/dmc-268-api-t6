"""The change of a rules simulation (#311): one pasted file as the review of a run sees it.

A pull request gives a run its diff rows and its diff map; a simulation has only what the user
pasted. Both views are read from one patch, so an anchor of a finding is a line of the prompt.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from app.modules.reviews.application.diff_map import (
    DiffMap,
    VcsProviderName,
    build_diff_map_from_facts,
)
from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.run_coverage import snapshot_vcs_file
from app.modules.reviews.application.unified_diff import (
    HUNK_HEADER,
    UnifiedDiffError,
    parse_hunks,
    split_lf,
)

# Git's null object id: no commit stands behind the old side or the policy of a paste.
NULL_REVISION = "0" * 40
# A line number or count of a pasted hunk header: no file of the size limit needs more digits,
# and ``int`` raises on thousands of them.
_MAX_NUMBER_DIGITS = 10


@dataclass(frozen=True)
class PastedChange:
    file: DiffSnapshot
    diff_map: DiffMap


def git_blob_oid(raw: bytes) -> str:
    """The Git object id ``raw`` would have as a blob."""
    return hashlib.sha1(b"blob %d\0" % len(raw) + raw, usedforsecurity=False).hexdigest()


def pasted_code(repository_id: UUID, path: str, content: str) -> PastedChange:
    """The whole file as added: line N of the new side is line N of the paste."""
    lines = split_lf(content)
    patch = [f"@@ -0,0 +1,{len(lines)} @@", *(f"+{line}" for line in lines)]
    return _change(repository_id, path, content, patch, status="added")


def pasted_diff(repository_id: UUID, path: str, content: str) -> PastedChange:
    """The hunks of a unified diff of one file; ``path`` names it, whatever its headers say.

    ``UnifiedDiffError`` refuses a paste without a hunk or a changed line, with a hunk that
    disagrees with its header, or with a second file.
    """
    change = _change(repository_id, path, content, _hunk_lines(content), status="modified")
    if not change.diff_map.files[0].anchorable:
        raise UnifiedDiffError("The hunks of the pasted diff are out of order")
    if not change.file.changes:
        raise UnifiedDiffError("The pasted diff changes no line")
    return change


def _hunk_lines(content: str) -> list[str]:
    lines = split_lf(content)
    # CRLF framing; the last line of a paste may have lost its line end.
    if lines and all(line.endswith("\r") for line in lines[:-1] or lines):
        lines = [line.removesuffix("\r") for line in lines]
    first = next((n for n, line in enumerate(lines) if HUNK_HEADER.match(line)), len(lines))
    return list(_with_blank_context(lines[first:]))


def _with_blank_context(lines: list[str]) -> Iterator[str]:
    """Give a blank context line back the space that editors and chats strip, as patch(1) does.

    Blank lines after a complete hunk are not part of the diff.
    """
    old_left = new_left = 0
    for line in lines:
        header = HUNK_HEADER.match(line)
        if header is not None:
            old_left, new_left = _line_counts(header)
            yield line
            continue
        if not line:
            if not old_left and not new_left:
                continue
            line = " "
        old_left -= line[0] in " -"
        new_left -= line[0] in " +"
        yield line


def _line_counts(header: re.Match[str]) -> tuple[int, int]:
    if any(len(number or "") > _MAX_NUMBER_DIGITS for number in header.groups()):
        raise UnifiedDiffError("A hunk header of the pasted diff has an oversized number")
    return int(header.group(2) or 1), int(header.group(4) or 1)


def _change(
    repository_id: UUID,
    path: str,
    content: str,
    patch: list[str],
    *,
    status: Literal["added", "modified"],
) -> PastedChange:
    rows = [row for hunk in parse_hunks(patch) for row in hunk.rows]
    additions = sum(row.kind == "added" for row in rows)
    deletions = sum(row.kind == "removed" for row in rows)
    text = "\n".join(patch)
    revision = git_blob_oid(content.encode("utf-8"))
    file = DiffSnapshot(
        filename=path,
        patch=text,
        review_patch=text,
        # The paste is the file of the new side only when it is the whole file.
        blob_sha=revision if status == "added" else None,
        status=status,
        additions=additions,
        deletions=deletions,
        changes=additions + deletions,
    )
    return PastedChange(
        file=file,
        diff_map=build_diff_map_from_facts(
            files=(snapshot_vcs_file(file),),
            # The provider and the number only name the map: there is no pull request.
            provider=VcsProviderName.GITHUB,
            repository_id=repository_id,
            code_change_number=0,
            policy_base_sha=NULL_REVISION,
            head_sha=revision,
            diff_old_sha=NULL_REVISION,
            incomplete_reasons=(),
        ),
    )
