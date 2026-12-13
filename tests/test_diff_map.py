"""DiffMap/v1: provider facts of one pull request diff, both sides of every hunk."""

from __future__ import annotations

from uuid import UUID

import pytest

from app.modules.reviews.application.diff_map import (
    ChangeType,
    DiffHunk,
    DiffMap,
    DiffOmissionReason,
    IncompleteReason,
    PatchState,
    RowKind,
    VcsProviderName,
    build_diff_map,
    diagnostic_text,
    is_supported_path,
    parse_incomplete_reasons,
    with_inventory_completeness,
)
from app.modules.reviews.application.prompt_builder import FileStatus, PullRequestMeta
from app.modules.reviews.application.publication_coordinates import gitlab_line_code
from app.modules.reviews.application.vcs_diff import PullRequestLocator, VcsFile, VcsPullRequest

_HEAD = "a" * 40
_BASE = "b" * 40
_MERGE_BASE = "c" * 40
_BLOB = "d" * 40
_REPOSITORY_ID = UUID("00000000-0000-0000-0000-000000000001")


def _pull_request(*, files_changed: int = 1, head_sha: str = _HEAD) -> VcsPullRequest:
    return VcsPullRequest(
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
            files_changed=files_changed,
            lines_added=0,
            lines_removed=0,
            is_draft=False,
            is_fork=False,
        ),
    )


def _file(
    filename: str = "src/app.py",
    *,
    status: FileStatus = "modified",
    patch: str | None = "@@ -1 +1 @@\n-old\n+new",
    additions: int = 1,
    deletions: int = 1,
    previous_filename: str | None = None,
) -> VcsFile:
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


def _build(*files: VcsFile, files_changed: int | None = None, head_sha: str = _HEAD) -> DiffMap:
    return build_diff_map(
        _pull_request(
            files_changed=len(files) if files_changed is None else files_changed,
            head_sha=head_sha,
        ),
        files,
        provider=VcsProviderName.GITHUB,
        repository_id=_REPOSITORY_ID,
        diff_old_sha=_MERGE_BASE,
    )


def _rows(hunk: DiffHunk) -> tuple[tuple[RowKind, int | None, int | None, str], ...]:
    return tuple((row.kind, row.old_line, row.new_line, row.text) for row in hunk.rows)


def test_hunk_rows_carry_the_line_number_of_each_side() -> None:
    patch = (
        "@@ -3,3 +3,4 @@ def f():\n context\n-old\n+new\n+extra\n tail\n"
        "@@ -10 +20 @@\n-gone\n+added"
    )
    diff_map = _build(_file(patch=patch, additions=3, deletions=2))

    file = diff_map.files[0]
    assert file.patch_state is PatchState.COMPLETE
    assert [(h.old_start, h.old_count, h.new_start, h.new_count) for h in file.hunks] == [
        (3, 3, 3, 4),
        (10, 1, 20, 1),
    ]
    assert _rows(file.hunks[0]) == (
        (RowKind.CONTEXT, 3, 3, "context"),
        (RowKind.REMOVED, 4, None, "old"),
        (RowKind.ADDED, None, 4, "new"),
        (RowKind.ADDED, None, 5, "extra"),
        (RowKind.CONTEXT, 5, 6, "tail"),
    )
    assert _rows(file.hunks[1]) == (
        (RowKind.REMOVED, 10, None, "gone"),
        (RowKind.ADDED, None, 20, "added"),
    )
    assert file.hunks[0].hunk_id != file.hunks[1].hunk_id
    assert all(hunk.complete for hunk in file.hunks)
    row_ids = [row.row_id for hunk in file.hunks for row in hunk.rows]
    assert len(set(row_ids)) == len(row_ids) == 7
    assert all(
        row.row_id.startswith(f"{hunk.hunk_id}:") for hunk in file.hunks for row in hunk.rows
    )


def test_vcs_provider_name_maps_known_and_rejects_unknown_strings() -> None:
    from app.modules.reviews.application.diff_map import vcs_provider_name

    assert vcs_provider_name("gitlab") is VcsProviderName.GITLAB
    assert vcs_provider_name("github") is VcsProviderName.GITHUB
    assert vcs_provider_name("bitbucket") is VcsProviderName.BITBUCKET
    with pytest.raises(ValueError, match="unsupported VCS provider"):
        vcs_provider_name("gitea")


def test_map_keeps_both_revisions_apart_from_the_policy_base() -> None:
    diff_map = _build(_file())

    assert diff_map.schema_version == 1
    assert diff_map.provider is VcsProviderName.GITHUB
    assert diff_map.repository_id == _REPOSITORY_ID
    assert diff_map.code_change_number == 7
    assert diff_map.policy_base_sha == _BASE
    assert diff_map.head_sha == _HEAD
    assert diff_map.diff_old_sha == _MERGE_BASE
    assert diff_map.file_list_complete is True
    assert diff_map.incomplete_reasons == ()


def test_missing_side_of_an_added_or_deleted_file_is_absent() -> None:
    added = "@@ -0,0 +1,2 @@\n+one\n+two"
    removed = "@@ -1,2 +0,0 @@\n-one\n-two"
    diff_map = _build(
        _file("new.py", status="added", patch=added, additions=2, deletions=0),
        _file("gone.py", status="removed", patch=removed, additions=0, deletions=2),
    )

    new, gone = diff_map.files
    assert (new.change_type, new.old_path, new.new_path) == (ChangeType.ADDED, None, "new.py")
    assert (gone.change_type, gone.old_path, gone.new_path) == (ChangeType.DELETED, "gone.py", None)
    assert gone.blob_sha is None
    assert [row.new_line for row in new.hunks[0].rows] == [1, 2]
    assert [row.old_line for row in gone.hunks[0].rows] == [1, 2]


def test_rename_keeps_both_paths_and_a_pure_rename_is_metadata_only() -> None:
    diff_map = _build(
        _file(
            "src/new.py",
            status="renamed",
            previous_filename="src/old.py",
            patch=None,
            additions=0,
            deletions=0,
        )
    )

    file = diff_map.files[0]
    assert (file.change_type, file.old_path, file.new_path) == (
        ChangeType.RENAMED,
        "src/old.py",
        "src/new.py",
    )
    assert file.patch_state is PatchState.METADATA_ONLY
    assert file.hunks == ()
    assert file.anchorable is False


def test_copy_without_its_source_path_has_an_unresolved_identity() -> None:
    file = _build(_file("src/copy.py", status="copied")).files[0]

    assert file.change_type is ChangeType.COPIED
    assert file.omission_reason is DiffOmissionReason.IDENTITY_UNRESOLVED
    assert file.hunks == ()


def test_file_id_separates_a_copy_from_its_source() -> None:
    diff_map = _build(
        _file("src/a.py"),
        _file("src/b.py", status="copied", previous_filename="src/a.py"),
    )

    source, copy = diff_map.files
    assert source.file_id != copy.file_id
    assert diff_map.file_by_id(copy.file_id) is copy
    assert diff_map.file_by_id("missing") is None


def test_patch_states_distinguish_missing_binary_combined_and_malformed() -> None:
    diff_map = _build(
        _file("missing.py", patch=None),
        _file("image.bin", patch="@@ -1 +1 @@\n-a\x00\n+b"),
        _file("merge.py", patch="@@@ -1,2 -1,2 +1,3 @@@\n  a\n++b"),
        _file("no_header.py", patch="+new"),
        _file("short.py", patch="@@ -1,2 +1,2 @@\n-old\n+new"),
        _file("long.py", patch="@@ -1 +1 @@\n-old\n+new\n+extra"),
        _file("prefix.py", patch="@@ -1 +1 @@\n-old\n+new\n?what"),
        _file("zero.py", patch="@@ -0 +1 @@\n-old\n+new"),
        _file(
            "overlap.py", patch="@@ -1 +1 @@\n-a\n+b\n@@ -1 +1 @@\n-a\n+b", additions=2, deletions=2
        ),
    )

    assert [file.patch_state for file in diff_map.files] == [
        PatchState.MISSING,
        PatchState.BINARY,
        PatchState.UNSUPPORTED,
        PatchState.MALFORMED,
        PatchState.MALFORMED,
        PatchState.MALFORMED,
        PatchState.MALFORMED,
        PatchState.MALFORMED,
        PatchState.MALFORMED,
    ]
    assert all(file.hunks == () and not file.anchorable for file in diff_map.files)


def test_patch_shorter_than_the_provider_statistics_is_truncated() -> None:
    file = _build(_file(additions=5, deletions=1)).files[0]

    assert file.patch_state is PatchState.TRUNCATED
    assert file.anchorable is False


def test_no_newline_marker_is_not_a_row_and_crlf_framing_is_removed() -> None:
    patch = "@@ -1 +1 @@\r\n-old\r\n\\ No newline at end of file\r\n+new\r\n"
    file = _build(_file(patch=patch)).files[0]

    assert file.patch_state is PatchState.COMPLETE
    assert _rows(file.hunks[0]) == (
        (RowKind.REMOVED, 1, None, "old"),
        (RowKind.ADDED, None, 1, "new"),
    )


def test_carriage_return_of_a_source_line_is_kept_under_lf_framing() -> None:
    # The hunk header ends with LF only, so the CR belongs to the lines of a CRLF file.
    file = _build(_file(patch="@@ -1 +1 @@\n-old\r\n+new\r")).files[0]

    assert file.patch_state is PatchState.COMPLETE
    assert _rows(file.hunks[0]) == (
        (RowKind.REMOVED, 1, None, "old\r"),
        (RowKind.ADDED, None, 1, "new\r"),
    )


def test_unsupported_path_keeps_the_file_in_the_map_without_its_content() -> None:
    diff_map = _build(_file("src\\app.py"), _file("src/ok.py"))

    bad, good = diff_map.files
    # The rejected name is diagnostic only: no canonical path carries it further.
    assert (bad.old_path, bad.new_path) == (None, None)
    assert (bad.provider_old_path, bad.provider_new_path) == ("src\\app.py", "src\\app.py")
    assert bad.omission_reason is DiffOmissionReason.UNSUPPORTED_PATH
    assert bad.hunks == ()
    assert bad.anchorable is False
    assert good.omission_reason is None
    assert good.anchorable is True
    assert (good.new_path, good.provider_new_path) == ("src/ok.py", "src/ok.py")


def test_rename_with_one_rejected_side_keeps_the_valid_side_but_stays_withheld() -> None:
    renamed = _file("src/ok.py", status="renamed", previous_filename="old\nname.py")
    other = _file("src/other.py", status="renamed", previous_filename="old\tname.py")
    diff_map = _build(renamed, other)

    file = diff_map.files[0]
    assert (file.old_path, file.new_path) == (None, "src/ok.py")
    assert file.provider_old_path == "old\nname.py"
    assert file.omission_reason is DiffOmissionReason.UNSUPPORTED_PATH
    assert file.hunks == ()
    # Two files with rejected names keep distinct identities.
    assert file.file_id != diff_map.files[1].file_id


def test_c1_control_character_in_a_path_is_rejected_like_any_other_control() -> None:
    # U+0085 NEXT LINE is a control character outside the C0 range and DEL.
    file = _build(_file("src/a\x85b.py")).files[0]

    assert file.omission_reason is DiffOmissionReason.UNSUPPORTED_PATH
    assert (file.old_path, file.new_path) == (None, None)
    assert file.provider_new_path == "src/a\x85b.py"
    assert file.hunks == ()
    assert file.anchorable is False


def test_path_contract_of_the_specification() -> None:
    assert is_supported_path("README.md")
    assert is_supported_path("src/файл с пробелом.py")
    assert is_supported_path("a!b/c?d/[e]/{f}.py")
    assert is_supported_path("/".join(["s"] * 128))
    assert is_supported_path("a" * 1024)
    for path in (
        "",
        "/abs.py",
        "a//b.py",
        "a/",
        "./a.py",
        "a/../b.py",
        "a\\b.py",
        "a\x00b.py",
        "a\nb.py",
        "a\x7fb.py",
        "a\x80b.py",
        "a\x85b.py",
        "a\x9fb.py",
        "a" * 1025,
        "/".join(["s"] * 129),
        "bad\ud800.py",
    ):
        assert not is_supported_path(path), path


def test_incomplete_file_list_is_recorded_not_assumed_complete() -> None:
    diff_map = _build(_file(), files_changed=2)

    assert diff_map.file_list_complete is False
    assert diff_map.incomplete_reasons == ("file_count_mismatch",)


def test_gitlab_cursors_match_context_section_nine_five_fixture() -> None:
    """Added rows on path ``a`` expose cursors before increment for GitLab line_code."""
    patch = "@@ -10,3 +10,4 @@\n before()\n-old_value()\n+new_value()\n+validate()\n after()"
    diff_map = _build(
        _file(
            filename="a",
            patch=patch,
            additions=2,
            deletions=1,
        )
    )
    rows = diff_map.files[0].hunks[0].rows
    added = [row for row in rows if row.kind is RowKind.ADDED]
    assert [(row.new_line, row.old_cursor, row.new_cursor) for row in added] == [
        (11, 12, 11),
        (12, 12, 12),
    ]
    assert gitlab_line_code("a", added[0].old_cursor, added[0].new_cursor) == (
        "86f7e437faa5a7fce15d1ddcb9eaeaea377667b8_12_11"
    )
    assert gitlab_line_code("a", added[1].old_cursor, added[1].new_cursor) == (
        "86f7e437faa5a7fce15d1ddcb9eaeaea377667b8_12_12"
    )


def test_digest_is_stable_for_the_same_input_and_changes_with_the_diff() -> None:
    first = _build(_file())

    assert first.digest == _build(_file()).digest
    assert len(first.digest) == 64
    assert first.digest != _build(_file(patch="@@ -1 +1 @@\n-old\n+other")).digest
    assert first.digest != _build(_file(), head_sha="e" * 40).digest
    assert first.files[0].file_id != _build(_file(), head_sha="e" * 40).files[0].file_id


def test_diagnostic_text_escapes_controls_and_keeps_ordinary_unicode() -> None:
    assert diagnostic_text("src/модуль\n.py") == "src/модуль\\x0a.py"
    assert diagnostic_text("src/модуль.py") == "src/модуль.py"


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("a" + chr(0x85) + "b", "a\\x85b"),
        ("a" + chr(0x202E) + "b", "a\\u202eb"),
        ("a" + chr(0x2028) + "b", "a\\u2028b"),
        ("a" + chr(0x2029) + "b", "a\\u2029b"),
        ("a" + chr(0xD800) + "b", "a\\ud800b"),
        ("a" + chr(0xE0001) + "b", "a\\U000e0001b"),
        ("a\x00b", "a\\x00b"),
    ],
    ids=["c1", "cf-bidi", "zl", "zp", "cs", "cf-astral", "nul"],
)
def test_diagnostic_text_escapes_c1_format_separator_and_surrogate_characters(
    path: str, expected: str
) -> None:
    assert diagnostic_text(path) == expected


def test_diagnostic_text_is_reversible_between_a_backslash_and_a_control() -> None:
    backslash_n, newline = "a\\nb", "a\nb"

    assert diagnostic_text(backslash_n) == "a\\\\nb"
    assert diagnostic_text(newline) == "a\\x0ab"
    assert diagnostic_text(backslash_n) != diagnostic_text(newline)
    assert diagnostic_text("src\\bad.py") == "src\\\\bad.py"


def test_diagnostic_text_is_bounded_and_never_cuts_an_escape() -> None:
    assert len(diagnostic_text("a" * 1024)) == 1024
    long = diagnostic_text("a" * 5000)
    assert long == "a" * 1024 + "…"
    # 1 021 letters and a newline: its four-character escape does not fit whole.
    cut = diagnostic_text("a" * 1021 + "\n" + "b" * 10)
    assert cut == "a" * 1021 + "…"
    fits = diagnostic_text("a" * 1020 + "\n")
    assert fits == "a" * 1020 + "\\x0a"
    # The bound counts characters, not UTF-8 bytes: a Cyrillic letter is two bytes.
    assert diagnostic_text("я" * 1024) == "я" * 1024
    assert diagnostic_text("я" * 1025) == "я" * 1024 + "…"


def test_digest_tracks_every_incomplete_reason_and_updates_when_reasons_shrink() -> None:
    collapsed = VcsFile(
        "vendor/lib.go",
        "modified",
        _BLOB,
        None,
        0,
        0,
        0,
        None,
        unknown_line_counts=True,
    )
    both = build_diff_map(
        _pull_request(files_changed=2),
        (collapsed,),
        provider=VcsProviderName.GITLAB,
        repository_id=_REPOSITORY_ID,
        diff_old_sha=_MERGE_BASE,
    )
    resolved_to_mismatch_only = with_inventory_completeness(
        both, incomplete_reasons=(IncompleteReason.FILE_COUNT_MISMATCH,)
    )

    assert both.incomplete_reasons == ("file_count_mismatch", "unknown_line_counts")
    assert resolved_to_mismatch_only.file_list_complete is False
    assert resolved_to_mismatch_only.incomplete_reasons == ("file_count_mismatch",)
    assert resolved_to_mismatch_only.digest != both.digest


@pytest.mark.parametrize(
    ("diff", "complete"),
    [
        ({"incomplete_reasons": "unknown_line_counts"}, False),
        ({"incomplete_reasons": [1]}, False),
        ({"incomplete_reasons": ["made_up_reason"]}, False),
        ({"incomplete_reasons": ["unknown_line_counts", "unknown_line_counts"]}, False),
        ({"incomplete_reasons": ["unknown_line_counts"]}, True),
        ({"incomplete_reasons": []}, False),
    ],
    ids=[
        "non-list",
        "non-str",
        "unknown-reason",
        "duplicate",
        "non-empty-when-complete",
        "empty-when-incomplete",
    ],
)
def test_parse_incomplete_reasons_rejects_malformed_or_inconsistent_pins(
    diff: dict[str, object], complete: bool
) -> None:
    assert parse_incomplete_reasons(diff, complete=complete) == (False, None)
    # Without the key: complete diff yields (), incomplete yields None (legacy fallback).
    assert parse_incomplete_reasons({}, complete=True) == (True, ())
    assert parse_incomplete_reasons({}, complete=False) == (True, None)
