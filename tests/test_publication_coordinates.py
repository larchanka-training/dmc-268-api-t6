"""GitLab publication coordinate serialization (CONTEXT §9.5, issue #171)."""

from __future__ import annotations

import hashlib
import logging
from uuid import UUID

import pytest

from app.modules.reviews.application.diff_map import DiffMap
from app.modules.reviews.application.publication_coordinates import (
    enrich_bitbucket_publication_finding,
    enrich_gitlab_publication_finding,
    gitlab_text_position,
)
from app.modules.reviews.application.review_output import (
    GitLabLineRangeEdge,
    PublishedFinding,
)
from tests.diff_map_fakes import build_diff_map_fixture as _build
from tests.diff_map_fakes import diff_map_file as _file

_SPEC_BASE = "1111111111111111111111111111111111111111"
_SPEC_START = "2222222222222222222222222222222222222222"
_SPEC_HEAD = "3333333333333333333333333333333333333333"
_VERSION = {
    "base_commit_sha": _SPEC_BASE,
    "start_commit_sha": _SPEC_START,
    "head_commit_sha": _SPEC_HEAD,
}

_SECTION_NINE_FIVE_PATCH = (
    "@@ -10,3 +10,4 @@\n before()\n-old_value()\n+new_value()\n+validate()\n after()"
)
_RANGE_LINE_CODE_SHA = "86f7e437faa5a7fce15d1ddcb9eaeaea377667b8"


def _section_nine_five_diff_map() -> DiffMap:
    return _build(
        _file(
            filename="a",
            patch=_SECTION_NINE_FIVE_PATCH,
            additions=2,
            deletions=1,
        )
    )


_FINDING_ID = UUID("00000000-0000-4000-8000-000000000601")


def test_published_finding_requires_finding_id() -> None:
    """#298 Part 5: omitting finding_id fails both mypy (call-arg) and runtime."""
    with pytest.raises(TypeError):
        PublishedFinding(  # type: ignore[call-arg]
            path="a",
            line=11,
            start_line=None,
            severity="high",
            category="correctness",
            title="Title",
            body="Body.",
            suggestion=None,
            confidence=0.9,
            rule_name=None,
        )


def test_gitlab_line_range_edge_requires_is_added() -> None:
    """#298 Part 5: omitting is_added on range edge fails both mypy (call-arg) and runtime."""
    with pytest.raises(TypeError):
        GitLabLineRangeEdge(line_code=f"{_RANGE_LINE_CODE_SHA}_12_11")  # type: ignore[call-arg]


def test_enrich_gitlab_finding_from_diff_map_matches_section_nine_five() -> None:
    """D-1: DiffMap fills GitLab position fields without manual gitlab_* on finding (#171)."""
    diff_map = _section_nine_five_diff_map()

    context = enrich_gitlab_publication_finding(
        diff_map,
        PublishedFinding(
            path="a",
            line=13,
            start_line=None,
            severity="medium",
            category="correctness",
            title="Trailing context",
            body="Comment on unchanged context after the edit hunk.",
            suggestion=None,
            confidence=0.85,
            rule_name=None,
            finding_id=_FINDING_ID,
        ),
    )
    assert gitlab_text_position(_VERSION, context) == {
        "position_type": "text",
        "base_sha": _SPEC_BASE,
        "start_sha": _SPEC_START,
        "head_sha": _SPEC_HEAD,
        "old_path": "a",
        "new_path": "a",
        "old_line": 12,
        "new_line": 13,
    }

    ranged = enrich_gitlab_publication_finding(
        diff_map,
        PublishedFinding(
            path="a",
            line=12,
            start_line=11,
            severity="high",
            category="correctness",
            title="Validation runs after change",
            body="Move the check before the mutation.",
            suggestion="validate()\nnew_value()",
            confidence=0.9,
            rule_name=None,
            finding_id=_FINDING_ID,
        ),
    )
    assert gitlab_text_position(_VERSION, ranged) == {
        "position_type": "text",
        "base_sha": _SPEC_BASE,
        "start_sha": _SPEC_START,
        "head_sha": _SPEC_HEAD,
        "old_path": "a",
        "new_path": "a",
        "new_line": 12,
        "line_range": {
            "start": {
                "line_code": f"{_RANGE_LINE_CODE_SHA}_12_11",
                "type": "new",
                "new_line": 11,
            },
            "end": {
                "line_code": f"{_RANGE_LINE_CODE_SHA}_12_12",
                "type": "new",
                "new_line": 12,
            },
        },
    }


def test_gitlab_line_range_on_context_rows_uses_old_type() -> None:
    """§9.5: context corners of a range use type old with both line numbers."""
    diff_map = _section_nine_five_diff_map()
    enriched = enrich_gitlab_publication_finding(
        diff_map,
        PublishedFinding(
            path="a",
            line=13,
            start_line=10,
            severity="medium",
            category="correctness",
            title="Context span",
            body="Both ends are unchanged context lines.",
            suggestion=None,
            confidence=0.85,
            rule_name=None,
            finding_id=_FINDING_ID,
        ),
    )
    line_range = gitlab_text_position(_VERSION, enriched)["line_range"]
    assert line_range == {
        "start": {
            "line_code": f"{_RANGE_LINE_CODE_SHA}_10_10",
            "type": "old",
            "old_line": 10,
            "new_line": 10,
        },
        "end": {
            "line_code": f"{_RANGE_LINE_CODE_SHA}_12_13",
            "type": "old",
            "old_line": 12,
            "new_line": 13,
        },
    }


def test_enrich_gitlab_finding_sets_rename_old_path_from_diff_map() -> None:
    diff_map = _build(
        _file(
            filename="new/a.py",
            previous_filename="old/a.py",
            status="renamed",
            patch="@@ -1,3 +1,3 @@\n unchanged\n-old\n+new\n tail",
            additions=1,
            deletions=1,
        )
    )
    enriched = enrich_gitlab_publication_finding(
        diff_map,
        PublishedFinding(
            path="new/a.py",
            line=2,
            start_line=None,
            severity="medium",
            category="correctness",
            title="Rename path",
            body="Comment after rename.",
            suggestion=None,
            confidence=0.8,
            rule_name=None,
            finding_id=_FINDING_ID,
        ),
    )
    position = gitlab_text_position(_VERSION, enriched)
    assert position["old_path"] == "old/a.py"
    assert position["new_path"] == "new/a.py"
    assert position["new_line"] == 2

    ranged = enrich_gitlab_publication_finding(
        diff_map,
        PublishedFinding(
            path="new/a.py",
            line=3,
            start_line=2,
            severity="medium",
            category="correctness",
            title="Rename range",
            body="Range across added and trailing context after rename.",
            suggestion=None,
            confidence=0.8,
            rule_name=None,
            finding_id=_FINDING_ID,
        ),
    )
    new_sha = hashlib.sha1(b"new/a.py").hexdigest()
    old_sha = hashlib.sha1(b"old/a.py").hexdigest()
    range_position = gitlab_text_position(_VERSION, ranged)
    assert range_position["line_range"] == {
        "start": {
            "line_code": f"{new_sha}_3_2",
            "type": "new",
            "new_line": 2,
        },
        "end": {
            "line_code": f"{new_sha}_3_3",
            "type": "old",
            "old_line": 3,
            "new_line": 3,
        },
    }
    assert new_sha != old_sha


def test_gitlab_mixed_range_corners_follow_row_types() -> None:
    """CONTEXT §9.5: mixed context->added and added->context corners use old vs new types."""
    diff_map = _section_nine_five_diff_map()
    context_to_added = enrich_gitlab_publication_finding(
        diff_map,
        PublishedFinding(
            path="a",
            line=11,
            start_line=10,
            severity="medium",
            category="correctness",
            title="Context to added",
            body="Starts on context line 10, ends on added line 11.",
            suggestion=None,
            confidence=0.85,
            rule_name=None,
            finding_id=_FINDING_ID,
        ),
    )
    assert gitlab_text_position(_VERSION, context_to_added)["line_range"] == {
        "start": {
            "line_code": f"{_RANGE_LINE_CODE_SHA}_10_10",
            "type": "old",
            "old_line": 10,
            "new_line": 10,
        },
        "end": {
            "line_code": f"{_RANGE_LINE_CODE_SHA}_12_11",
            "type": "new",
            "new_line": 11,
        },
    }

    added_to_context = enrich_gitlab_publication_finding(
        diff_map,
        PublishedFinding(
            path="a",
            line=13,
            start_line=12,
            severity="medium",
            category="correctness",
            title="Added to context",
            body="Starts on added line 12, ends on context line 13.",
            suggestion=None,
            confidence=0.85,
            rule_name=None,
            finding_id=_FINDING_ID,
        ),
    )
    assert gitlab_text_position(_VERSION, added_to_context)["line_range"] == {
        "start": {
            "line_code": f"{_RANGE_LINE_CODE_SHA}_12_12",
            "type": "new",
            "new_line": 12,
        },
        "end": {
            "line_code": f"{_RANGE_LINE_CODE_SHA}_12_13",
            "type": "old",
            "old_line": 12,
            "new_line": 13,
        },
    }


def _finding(*, path: str = "a", line: int = 12) -> PublishedFinding:
    return PublishedFinding(
        path=path,
        line=line,
        start_line=None,
        severity="high",
        category="correctness",
        title="Title",
        body="Body.",
        suggestion=None,
        confidence=0.9,
        rule_name=None,
        finding_id=_FINDING_ID,
    )


def test_enrich_gitlab_finding_logs_diagnostic_records_on_exit_paths(
    caplog: pytest.LogCaptureFixture,
) -> None:
    diff_map = _section_nine_five_diff_map()

    with caplog.at_level(
        logging.DEBUG, logger="app.modules.reviews.application.publication_coordinates"
    ):
        missing_file = enrich_gitlab_publication_finding(diff_map, _finding(path="missing.py"))
        missing_line = enrich_gitlab_publication_finding(diff_map, _finding(line=999))
        no_updates = enrich_gitlab_publication_finding(diff_map, _finding(line=12))

    assert missing_file.gitlab_old_line is None
    assert missing_line.gitlab_old_line is None
    assert no_updates.gitlab_old_line is None
    warnings = [r.message for r in caplog.records if r.levelno == logging.WARNING]
    debugs = [r.message for r in caplog.records if r.levelno == logging.DEBUG]
    assert len(warnings) == 2
    assert "missing.py" in warnings[0]
    assert "line 999" in warnings[1]
    assert len(debugs) == 1
    assert "no coordinate updates" in debugs[0]


def test_enrich_bitbucket_finding_logs_warning_when_diff_map_or_anchor_missing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    diff_map = _section_nine_five_diff_map()

    with caplog.at_level(
        logging.WARNING, logger="app.modules.reviews.application.publication_coordinates"
    ):
        no_map = enrich_bitbucket_publication_finding(None, _finding())
        no_anchor = enrich_bitbucket_publication_finding(diff_map, _finding(line=999))

    assert no_map.bitbucket_anchor_valid is False
    assert no_anchor.bitbucket_anchor_valid is False
    assert len(caplog.records) == 2
    assert "DiffMap missing" in caplog.records[0].message
    assert "could not anchor" in caplog.records[1].message
