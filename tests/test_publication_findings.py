"""Non-PG unit tests for publication finding mapping, DiffMap rebuild, and provider gate (#298)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

from app.common.infrastructure.db.enums import (
    CodeChangeState,
    FindingCategory,
    FindingSeverity,
    RunState,
)
from app.modules.repositories.infrastructure.models import ProviderInstallation, Repository
from app.modules.reviews.application.diff_map import VcsProviderName
from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.post_processing_diff_map import diff_map_from_snapshots
from app.modules.reviews.infrastructure.models import CodeChange, CodeChangeDiff, Finding, Run
from app.modules.reviews.infrastructure.publication_findings import published_finding_from_row
from app.modules.reviews.infrastructure.run_lifecycle_store import SqlAlchemyRunLifecycleStore
from app.modules.reviews.infrastructure.run_repository import load_publication_diff_map
from tests.diff_map_fakes import build_diff_map_fixture, diff_map_file

_RUN_ID = UUID("00000000-0000-4000-8000-000000000601")
_REPO_ID = UUID("00000000-0000-4000-8000-000000000602")
_INSTALL_ID = UUID("00000000-0000-4000-8000-000000000603")
_PR_ID = UUID("00000000-0000-4000-8000-000000000604")
_FINDING_ID = UUID("00000000-0000-4000-8000-000000000605")
_HEAD_SHA = "a" * 40
_BASE_SHA = "b" * 40
_PATCH = "@@ -10,3 +10,4 @@\n before()\n-old_value()\n+new_value()\n+validate()\n after()"


class _ScalarResult:
    def __init__(self, values: list[Any]) -> None:
        self._values = values

    def all(self) -> list[Any]:
        return list(self._values)


class _ExecuteResult:
    def __init__(self, *, row: Any = None, scalars: list[Any] | None = None) -> None:
        self._row = row
        self._scalars = scalars or []

    def one_or_none(self) -> Any:
        return self._row

    def scalars(self) -> _ScalarResult:
        return _ScalarResult(self._scalars)


class _FakePublicationSession:
    """Minimal AsyncSession stub for DiffMap rebuild and publication context tests."""

    def __init__(self, *, provider: str, snapshots: list[CodeChangeDiff]) -> None:
        self.provider = provider
        self.snapshots = snapshots
        self.scalar_calls = 0
        self.execute_calls: list[str] = []

    async def get(self, model: object, key: object, **kwargs: object) -> None:
        return None

    async def scalar(self, statement: object) -> UUID:
        self.scalar_calls += 1
        return UUID("00000000-0000-4000-8000-000000000699")

    async def execute(self, statement: object) -> _ExecuteResult:
        sql = str(statement)
        self.execute_calls.append(sql)
        if "FROM runs" in sql and "provider_installations" in sql:
            return _ExecuteResult(
                row=(_HEAD_SHA, _BASE_SHA, _REPO_ID, 7, self.provider),
            )
        if "FROM code_change_diffs" in sql:
            return _ExecuteResult(scalars=self.snapshots)
        raise AssertionError(f"unexpected SQL statement: {sql}")


def _finding_row(*, line_start: int = 13, line_end: int | None = None) -> Finding:
    return Finding(
        id=_FINDING_ID,
        run_id=_RUN_ID,
        file_path="src/a.py",
        line_start=line_start,
        line_end=line_end,
        severity=FindingSeverity.HIGH,
        confidence=Decimal("0.90"),
        category=FindingCategory.CORRECTNESS,
        suggestion=None,
        title="Context finding",
        body="Body.",
        rule_name=None,
        inline_comment=True,
        published=False,
        created_at=datetime.now(UTC),
    )


def _diff_row() -> CodeChangeDiff:
    return CodeChangeDiff(
        id=UUID("00000000-0000-4000-8000-000000000610"),
        run_id=_RUN_ID,
        code_change_id=_PR_ID,
        head_sha=_HEAD_SHA,
        filename="src/a.py",
        patch=_PATCH,
        status="modified",
        previous_filename=None,
        additions=2,
        deletions=1,
        changes=3,
    )


def test_diff_map_from_snapshots_keeps_explicit_gitlab_provider() -> None:
    diff_map = diff_map_from_snapshots(
        repository_id=_REPO_ID,
        code_change_number=7,
        head_sha=_HEAD_SHA,
        base_sha=_BASE_SHA,
        diff_old_sha=None,
        snapshots=[
            DiffSnapshot(
                "src/a.py", _PATCH, "d" * 40, "modified", additions=2, deletions=1, changes=3
            )
        ],
        provider=VcsProviderName.GITLAB,
    )
    assert diff_map.provider is VcsProviderName.GITLAB


def test_published_finding_from_row_routes_by_provider_and_warns_without_map(
    caplog: pytest.LogCaptureFixture,
) -> None:
    diff_map = build_diff_map_fixture(
        diff_map_file("src/a.py", patch=_PATCH, additions=2, deletions=1)
    )
    row = _finding_row(line_start=13)

    github_item = published_finding_from_row(row, diff_map, provider="github")
    assert github_item.gitlab_old_line is None
    assert github_item.bitbucket_anchor_valid is True

    gitlab_item = published_finding_from_row(row, diff_map, provider="gitlab")
    assert gitlab_item.gitlab_old_line == 12

    bitbucket_missing = published_finding_from_row(
        _finding_row(line_start=999), diff_map, provider="bitbucket"
    )
    assert bitbucket_missing.bitbucket_anchor_valid is False

    with caplog.at_level(
        logging.WARNING, logger="app.modules.reviews.infrastructure.publication_findings"
    ):
        no_map_gitlab = published_finding_from_row(row, None, provider="gitlab")
    assert no_map_gitlab.gitlab_old_line is None
    assert "Publication DiffMap missing" in caplog.text


def test_load_publication_diff_map_preserves_provider_and_handles_missing_run() -> None:
    import asyncio

    gitlab_session = _FakePublicationSession(provider="gitlab", snapshots=[_diff_row()])
    rebuilt = asyncio.run(
        load_publication_diff_map(gitlab_session, _RUN_ID)  # type: ignore[arg-type]
    )
    assert rebuilt is not None
    assert rebuilt.provider is VcsProviderName.GITLAB
    assert [item.new_path for item in rebuilt.files] == ["src/a.py"]

    class _MissingRunSession(_FakePublicationSession):
        async def execute(self, statement: object) -> _ExecuteResult:
            return _ExecuteResult(row=None)

    assert (
        asyncio.run(
            load_publication_diff_map(
                _MissingRunSession(provider="gitlab", snapshots=[]),  # type: ignore[arg-type]
                _RUN_ID,
            )
        )
        is None
    )


def test_publication_context_provider_gate_enriches_gitlab_and_skips_github() -> None:
    """Non-PG regression gate: GitLab loads DiffMap in _publication_context; GitHub skips it."""
    import asyncio

    def _run_context(provider: str) -> tuple[Any, _FakePublicationSession]:
        session = _FakePublicationSession(provider=provider, snapshots=[_diff_row()])
        run = Run(
            id=_RUN_ID,
            code_change_id=_PR_ID,
            base_sha=_BASE_SHA,
            head_sha=_HEAD_SHA,
            state=RunState.PUBLISHING,
            review_body="## Review summary",
            origin_provider_installation_id=_INSTALL_ID,
        )
        pr = CodeChange(
            id=_PR_ID,
            repository_id=_REPO_ID,
            external_number=7,
            head_sha=_HEAD_SHA,
            base_sha=_BASE_SHA,
            state=CodeChangeState.OPEN,
        )
        repo = Repository(
            id=_REPO_ID,
            provider_installation_id=_INSTALL_ID,
            external_id=101,
            full_name="group/project",
        )
        install = ProviderInstallation(
            id=_INSTALL_ID,
            workspace_id=UUID("00000000-0000-4000-8000-000000000606"),
            provider=provider,
            external_id=17,
        )
        store = SqlAlchemyRunLifecycleStore(session)  # type: ignore[arg-type]
        ctx = asyncio.run(
            store._publication_context(run, pr, repo, install, [_finding_row(line_start=13)])
        )
        return ctx, session

    gitlab_ctx, gitlab_session = _run_context("gitlab")
    assert len(gitlab_ctx.findings) == 1
    assert gitlab_ctx.findings[0].gitlab_old_line == 12
    assert any("FROM code_change_diffs" in sql for sql in gitlab_session.execute_calls)

    github_ctx, github_session = _run_context("github")
    assert len(github_ctx.findings) == 1
    assert github_ctx.findings[0].gitlab_old_line is None
    assert github_session.execute_calls == []


def test_saved_publication_plan_reads_pre_deploy_legacy_gitlab_keys_and_rejects_unknown() -> None:
    """#298 Part 5 P1: pre-deploy plans with flat gitlab_line_range_* keys remain readable."""
    from pydantic import ValidationError

    from app.modules.reviews.application.review_output import (
        GitLabLineRange,
        GitLabLineRangeEdge,
    )
    from app.modules.reviews.infrastructure.publication_plan import SavedPublicationPlan

    finding_single = UUID("00000000-0000-4000-8000-000000000711")
    finding_range = UUID("00000000-0000-4000-8000-000000000712")
    legacy_payload = {
        "head_sha": _HEAD_SHA,
        "idempotency_key": "k" * 64,
        "review_event": "COMMENT",
        "findings_hash": "h" * 64,
        "review_body": "## Review summary",
        "finding_ids": [str(finding_single), str(finding_range)],
        "findings": [
            {
                "path": "a",
                "line": 13,
                "start_line": None,
                "severity": "medium",
                "category": "correctness",
                "title": "Single line",
                "body": "Legacy single line.",
                "suggestion": None,
                "confidence": 0.85,
                "rule_name": None,
                "finding_id": str(finding_single),
                "gitlab_old_path": None,
                "gitlab_old_line": 12,
                "gitlab_old_line_only": False,
                "gitlab_line_range_start_code": None,
                "gitlab_line_range_end_code": None,
                "gitlab_line_range_start_is_added": None,
                "gitlab_line_range_end_is_added": None,
                "gitlab_line_range_start_old_line": None,
                "gitlab_line_range_end_old_line": None,
                "bitbucket_old_line": None,
                "bitbucket_anchor_valid": True,
                "rule_link": None,
            },
            {
                "path": "a",
                "line": 13,
                "start_line": 12,
                "severity": "high",
                "category": "correctness",
                "title": "Ranged",
                "body": "Legacy multiline.",
                "suggestion": None,
                "confidence": 0.9,
                "rule_name": None,
                "finding_id": str(finding_range),
                "gitlab_old_path": None,
                "gitlab_old_line": 12,
                "gitlab_old_line_only": False,
                "gitlab_line_range_start_code": "abc_12_12",
                "gitlab_line_range_end_code": "abc_12_13",
                "gitlab_line_range_start_is_added": True,
                "gitlab_line_range_end_is_added": False,
                "gitlab_line_range_start_old_line": None,
                "gitlab_line_range_end_old_line": 12,
                "bitbucket_old_line": None,
                "bitbucket_anchor_valid": True,
                "rule_link": None,
            },
        ],
    }

    plan = SavedPublicationPlan.from_json(legacy_payload)
    assert plan.findings[0].gitlab_line_range is None
    assert plan.findings[0].gitlab_old_line == 12
    assert plan.findings[1].gitlab_line_range == GitLabLineRange(
        start=GitLabLineRangeEdge(line_code="abc_12_12", is_added=True, old_line=None),
        end=GitLabLineRangeEdge(line_code="abc_12_13", is_added=False, old_line=12),
    )

    with pytest.raises(ValidationError):
        SavedPublicationPlan.from_json({**legacy_payload, "unexpected_key": 1})
