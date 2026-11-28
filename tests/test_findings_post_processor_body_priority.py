"""The review body keeps the highest-priority body-only finding (#325 Part 1)."""

from __future__ import annotations

from app.modules.reviews.application.findings_post_processor import (
    REVIEW_BODY_CHAR_BUDGET,
    FindingsPostProcessor,
    finalize_stored_review_body,
)
from app.modules.reviews.application.review_output import ReviewOutput
from app.modules.reviews.application.run_coverage import CoverageStatus, RunCoverage
from tests.findings_post_processor_fakes import (
    _added_file_diff_map,
    _body_only_accounted_in_review_body,
    finding,
)

_HIGH_TITLE = "High severity overflow"
_INFO_TITLES = ("Info note 1", "Info note 2", "Info note 3", "Info note 4")
_STORED_TITLES = (*_INFO_TITLES, _HIGH_TITLE)
_RUN_URL = "https://ui.test/runs/11111111-1111-1111-1111-111111111111"
_BODY_COUNT = 5


def test_review_body_keeps_the_highest_priority_body_only_finding_visible() -> None:
    """Probe: a high inline overflow stays visible; only info findings are omitted."""
    critical = finding(
        title="Critical blocking defect",
        severity="critical",
        confidence=0.9,
        body="A blocking defect stays on the diff.",
        suggestion=None,
    )
    high = finding(
        title=_HIGH_TITLE,
        severity="high",
        confidence=0.95,
        body="h" * 1200,
        suggestion=None,
    )
    infos = tuple(
        finding(
            title=title,
            severity="info",
            confidence=0.3,
            body="i" * 1200,
            suggestion=None,
        )
        for title in _INFO_TITLES
    )
    parsed = ReviewOutput.model_validate(
        {
            "findings": [critical, high, *infos],
            "summary": {
                "problem": "A required value is not validated.",
                "done_well": "The endpoint remains small.",
                "effort": "small",
            },
        }
    )
    paths = frozenset({"app/example.py"})
    processed = FindingsPostProcessor.from_default_patterns().process(
        parsed,
        diff_map=_added_file_diff_map("app/example.py", 14),
        checked_paths=paths,
        rule_names=frozenset({"Naming Consistency"}),
        repository_max_inline=1,
        coverage=RunCoverage(
            CoverageStatus.COMPLETE,
            1,
            total_files=1,
            file_list_complete=True,
            durable_reviewable_paths=paths,
        ),
    )

    assert [item.finding.title for item in processed.inline] == ["Critical blocking defect"]
    assert [item.finding.title for item in processed.body_only] == list(_STORED_TITLES)
    _assert_priority_visible(processed.review_body, processed.omitted_body_only_count)

    finalized = finalize_stored_review_body(
        parsed,
        processed,
        checked_paths=paths,
        severity_threshold="all",
        below_threshold=0,
        run_url=_RUN_URL,
    )
    assert [item.finding.title for item in finalized.body_only] == list(_STORED_TITLES)
    _assert_priority_visible(finalized.review_body, finalized.omitted_body_only_count)
    assert finalized.review_body.endswith(_RUN_URL)
    assert _body_only_accounted_in_review_body(finalized.review_body) == _BODY_COUNT


def _assert_priority_visible(review_body: str, omitted_body_only_count: int) -> None:
    listed = _additional_finding_titles(review_body)
    hidden = tuple(title for title in _STORED_TITLES if title not in listed)
    assert _HIGH_TITLE in listed
    assert hidden
    assert set(hidden) <= set(_INFO_TITLES)
    assert len(listed) + omitted_body_only_count == _BODY_COUNT
    assert len(review_body) <= REVIEW_BODY_CHAR_BUDGET


def _additional_finding_titles(review_body: str) -> tuple[str, ...]:
    marker = "\n## Additional findings\n"
    start = review_body.index(marker)
    tail = review_body[start + len(marker) :]
    footer_at = tail.find("\n\n**Ещё ")
    if footer_at >= 0:
        tail = tail[:footer_at]
    titles: list[str] = []
    for line in tail.splitlines():
        if line.startswith("- **"):
            titles.append(line.removeprefix("- **").split("**", 1)[0])
    return tuple(titles)
