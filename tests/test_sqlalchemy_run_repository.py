import asyncio
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID

import pytest
from sqlalchemy import Select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.infrastructure.db.enums import (
    Engine,
    FindingCategory,
    FindingSeverity,
    FindingSide,
    RunState,
    SeverityThreshold,
)
from app.modules.auth.application.scope import AuthScope
from app.modules.reviews.application.diff_map import IncompleteReason, VcsProviderName
from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.list_runs import RunCursor
from app.modules.reviews.application.post_processing_diff_map import diff_map_from_snapshots
from app.modules.reviews.infrastructure.run_repository import (
    SqlAlchemyReviewOutputRepository,
    SqlAlchemyRunRepository,
    authorized_run,
)


class FakeResult:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[Any, ...]]:
        return self._rows

    def one_or_none(self) -> tuple[Any, ...] | None:
        assert len(self._rows) <= 1
        return self._rows[0] if self._rows else None


class FakeSession:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.rows = rows
        self.statement: Select[Any] | None = None

    async def execute(self, statement: Select[Any]) -> FakeResult:
        self.statement = statement
        return FakeResult(self.rows)

    async def scalar(self, statement: Select[Any]) -> Any:
        self.statement = statement
        if self.rows and self.rows[0]:
            return self.rows[0][0]
        return None


class FakeSessionContext(AbstractAsyncContextManager[FakeSession]):
    def __init__(self, session: FakeSession) -> None:
        self._session = session

    async def __aenter__(self) -> FakeSession:
        return self._session

    async def __aexit__(self, *args: object) -> None:
        return None


class FakeSessionFactory:
    def __init__(self, session: FakeSession) -> None:
        self._session = session

    def __call__(self) -> FakeSessionContext:
        return FakeSessionContext(self._session)


class CancelSession:
    def __init__(self, run: SimpleNamespace | None) -> None:
        self.run = run
        self.statement: Select[Any] | None = None

    async def scalar(self, statement: Select[Any]) -> SimpleNamespace | None:
        # The row lock is the first statement; NOTIFY lookups follow it.
        if self.statement is None:
            self.statement = statement
        return self.run

    async def flush(self) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def execute(self, statement: Select[Any]) -> None:
        return None


def test_sqlalchemy_run_repository_filters_and_orders_with_a_tied_timestamp_cursor() -> None:
    created_at = datetime(2026, 9, 24, tzinfo=UTC)
    run = SimpleNamespace(
        id=UUID("00000000-0000-0000-0000-000000000001"),
        state=RunState.SUCCEEDED,
        engine=Engine.FAST,
        attempt=1,
        cancel_requested=False,
        started_at=created_at,
        finished_at=None,
        error_code=None,
        error_message=None,
        head_sha="a" * 40,
        created_at=created_at,
        trigger="webhook",
        triggered_by="octocat",
        data_purged_at=None,
    )
    code_change = SimpleNamespace(
        external_number=5, title="Review me", web_url="https://example.test/pull/5"
    )
    session = FakeSession(
        [(run, code_change, "org/repo", "gpt-test", 3, True, 12, 5, Decimal("0.25"), "github")]
    )
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session)),
        allow_unscoped=True,
    )

    items = asyncio.run(
        repository.list_runs(
            status="succeeded",
            repository="org/repo",
            cursor=RunCursor(created_at=created_at, id=run.id),
            limit=2,
        )
    )

    assert items[0].status is RunState.SUCCEEDED
    assert items[0].engine is Engine.FAST
    assert items[0].repo == "org/repo"
    assert items[0].model == "gpt-test"
    assert items[0].action_count == 3
    assert items[0].summary_only is True
    assert items[0].provider == "github"
    assert items[0].usage.tokens_in == 12
    assert items[0].usage.tokens_out == 5
    assert items[0].usage.cost_usd == Decimal("0.25")
    assert items[0].triggered_by == "octocat"
    assert items[0].head_sha == "a" * 40
    assert session.statement is not None
    compiled = session.statement.compile()
    sql = str(compiled)
    lowered_sql = sql.lower()
    assert "runs.state =" in sql
    assert "repositories.full_name =" in sql
    assert "coalesce(" in lowered_sql
    assert "sum(usage_events.tokens_in)" in lowered_sql
    assert "sum(usage_events.tokens_out)" in lowered_sql
    assert "sum(usage_events.cost_usd)" in lowered_sql
    # One row comparison, the same order as ORDER BY: an index condition, not a filter (#456).
    assert "(runs.created_at, runs.id) <" in sql
    assert "ORDER BY runs.created_at DESC, runs.id DESC" in sql
    assert "succeeded" in compiled.params.values()
    assert "org/repo" in compiled.params.values()
    assert list(compiled.params.values()).count(created_at) == 1
    assert run.id in compiled.params.values()


def test_sqlalchemy_run_repository_gets_detail_with_one_summary_query() -> None:
    created_at = datetime(2026, 9, 24, tzinfo=UTC)
    run = SimpleNamespace(
        id=UUID("00000000-0000-0000-0000-000000000001"),
        state=RunState.SUCCEEDED,
        engine=Engine.FAST,
        attempt=1,
        cancel_requested=False,
        started_at=created_at,
        finished_at=None,
        error_code=None,
        error_message=None,
        head_sha="a" * 40,
        created_at=created_at,
        trigger="rerun",
        triggered_by="octocat",
        data_purged_at=None,
    )
    code_change = SimpleNamespace(
        external_number=5, title="Review me", web_url="https://example.test/pull/5"
    )
    session = FakeSession([(run, code_change, "org/repo", None, 4, False, 0, 0, 0, "github")])
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session)),
        allow_unscoped=True,
    )

    item = asyncio.run(repository.get_run(run.id))

    assert item is not None
    assert item.model is None
    assert item.action_count == 4
    assert item.trigger == "rerun"
    assert item.triggered_by == "octocat"
    assert item.provider == "github"
    assert item.created_at == created_at
    assert session.statement is not None
    compiled = session.statement.compile()
    sql = str(compiled)
    lowered_sql = sql.lower()
    assert "WHERE runs.id =" in sql
    assert "SELECT usage_events.model" in sql
    assert "SELECT count(*)" in sql
    assert "coalesce(" in lowered_sql
    assert "sum(usage_events.tokens_in)" in lowered_sql
    assert "sum(usage_events.tokens_out)" in lowered_sql
    assert "sum(usage_events.cost_usd)" in lowered_sql
    assert run.id in compiled.params.values()


@pytest.mark.parametrize(
    ("data_purged_at", "data_purged"),
    [
        pytest.param(datetime(2026, 11, 6, tzinfo=UTC), True, id="purged"),
        pytest.param(None, False, id="not-purged"),
    ],
)
def test_sqlalchemy_run_repository_maps_the_purge_marker_to_data_purged(
    data_purged_at: datetime | None, data_purged: bool
) -> None:
    created_at = datetime(2026, 9, 24, tzinfo=UTC)
    run = SimpleNamespace(
        id=UUID("00000000-0000-0000-0000-000000000001"),
        state=RunState.SUCCEEDED,
        engine=Engine.FAST,
        attempt=1,
        cancel_requested=False,
        started_at=created_at,
        finished_at=created_at,
        error_code=None,
        error_message=None,
        head_sha="a" * 40,
        created_at=created_at,
        trigger="webhook",
        triggered_by=None,
        data_purged_at=data_purged_at,
    )
    code_change = SimpleNamespace(
        external_number=5, title="Review me", web_url="https://example.test/pull/5"
    )
    session = FakeSession([(run, code_change, "org/repo", None, 4, False, 0, 0, 0, "github")])
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session)),
        allow_unscoped=True,
    )

    item = asyncio.run(repository.get_run(run.id))

    assert item is not None
    assert item.data_purged is data_purged


def test_sqlalchemy_run_repository_cancels_only_the_locked_target_run() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000001")
    run = SimpleNamespace(state=RunState.QUEUED, cancel_requested=False, attempt=0)
    session = CancelSession(run)
    repository = SqlAlchemyRunRepository(allow_unscoped=True, session=cast(AsyncSession, session))

    result = asyncio.run(repository.request_cancel(run_id))

    assert result.found is True
    assert result.changed is True
    assert run.state is RunState.CANCELLED
    assert run.cancel_requested is False
    assert session.statement is not None
    compiled = session.statement.compile()
    assert "FOR UPDATE" in str(compiled)
    assert run_id in compiled.params.values()


@pytest.mark.parametrize("state", [RunState.RUNNING, RunState.PUBLISHING])
def test_sqlalchemy_run_repository_requests_cancellation_for_active_run(state: RunState) -> None:
    run = SimpleNamespace(state=state, cancel_requested=False)
    repository = SqlAlchemyRunRepository(
        allow_unscoped=True, session=cast(AsyncSession, CancelSession(run))
    )

    result = asyncio.run(repository.request_cancel(UUID("00000000-0000-0000-0000-000000000001")))

    assert result.found is True
    assert result.changed is True
    assert run.state is state
    assert run.cancel_requested is True


def test_sqlalchemy_run_repository_returns_only_published_comments_with_side_mapping() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000001")
    right_finding = SimpleNamespace(
        id=UUID("00000000-0000-0000-0000-000000000002"),
        file_path="app/service.py",
        line_start=23,
        line_end=25,
        side=FindingSide.RIGHT,
        severity=FindingSeverity.HIGH,
        category=FindingCategory.CORRECTNESS,
        title="Incorrect transition",
        body="Validation is skipped.",
        rule_name="state-machine",
        created_at=datetime(2026, 9, 25, tzinfo=UTC),
    )
    left_finding = SimpleNamespace(
        id=UUID("00000000-0000-0000-0000-000000000003"),
        file_path="app/service.py",
        line_start=17,
        line_end=19,
        side=FindingSide.LEFT,
        severity=FindingSeverity.MEDIUM,
        category=FindingCategory.READABILITY,
        title="Old code",
        body="Remove this branch.",
        rule_name=None,
        created_at=datetime(2026, 9, 25, tzinfo=UTC),
    )
    session = FakeSession([(run_id, right_finding), (run_id, left_finding)])
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session)),
        allow_unscoped=True,
    )

    comments = asyncio.run(repository.get_published_comments(run_id))

    assert comments is not None
    assert [(comment.old_line, comment.new_line) for comment in comments] == [
        (None, 23),
        (17, None),
    ]
    assert comments[0].file == "app/service.py"
    assert comments[0].end_line == 25
    assert comments[0].created_at == datetime(2026, 9, 25, tzinfo=UTC)
    assert comments[0].rule_name == "state-machine"
    assert comments[1].rule_name is None
    assert session.statement is not None
    sql = str(session.statement.compile())
    assert "LEFT OUTER JOIN findings" in sql
    assert "findings.published IS true" in sql
    assert "WHERE runs.id =" in sql


def test_sqlalchemy_run_repository_returns_empty_comments_for_an_existing_run() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000001")
    session = FakeSession([(run_id, None)])
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session)),
        allow_unscoped=True,
    )

    comments = asyncio.run(repository.get_published_comments(run_id))

    assert comments == []


def test_sqlalchemy_run_repository_projects_ordered_actions_and_full_response() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000001")
    started_at = datetime(2026, 9, 24, tzinfo=UTC)
    action = SimpleNamespace(
        id=UUID("00000000-0000-0000-0000-000000000003"),
        run_id=run_id,
        index=3,
        tool="github.get_file",
        request={"path": "app/service.py"},
        response={"content": "small"},
        response_ref=None,
        started_at=started_at,
        duration_ms=42,
    )
    actions_session = FakeSession([(run_id, action)])
    actions_repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(actions_session)),
        allow_unscoped=True,
    )

    actions = asyncio.run(actions_repository.get_run_actions(run_id))

    assert actions is not None
    assert actions[0].id == UUID("00000000-0000-0000-0000-000000000003")
    assert actions[0].run_id == run_id
    assert actions[0].index == 3
    assert actions[0].response == {"content": "small"}
    assert actions_session.statement is not None
    actions_sql = str(actions_session.statement.compile())
    assert "LEFT OUTER JOIN run_actions" in actions_sql
    assert "WHERE runs.id =" in actions_sql
    assert "ORDER BY run_actions.index ASC" in actions_sql

    response_session = FakeSession([({"content": "complete"}, None)])
    response_repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(response_session)),
        allow_unscoped=True,
    )

    response = asyncio.run(response_repository.get_run_action_response(run_id, 3))

    assert response is not None
    assert response.response == {"content": "complete"}
    assert response_session.statement is not None
    response_sql = str(response_session.statement.compile())
    assert "FROM run_actions JOIN runs" in response_sql
    assert "run_actions.index =" in response_sql
    assert run_id in response_session.statement.compile().params.values()
    assert 3 in response_session.statement.compile().params.values()


def test_sqlalchemy_run_repository_returns_empty_actions_for_existing_run() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000001")
    session = FakeSession([(run_id, None)])
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session)),
        allow_unscoped=True,
    )

    actions = asyncio.run(repository.get_run_actions(run_id))

    assert actions == []


def test_sqlalchemy_run_repository_reads_snapshots_for_the_run_head_sha() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000001")
    session = FakeSession(
        [
            (
                run_id,
                SimpleNamespace(
                    filename="app/service.py",
                    patch="diff --git a/app/service.py b/app/service.py",
                    review_patch=None,
                    blob_sha="a" * 40,
                    status="modified",
                    previous_filename=None,
                    additions=1,
                    deletions=1,
                    changes=2,
                    omission_reason=None,
                    summary_only=False,
                    unknown_line_counts=False,
                ),
            ),
            (
                run_id,
                SimpleNamespace(
                    filename="generated.lock",
                    patch=None,
                    review_patch=None,
                    blob_sha=None,
                    status="modified",
                    previous_filename=None,
                    additions=0,
                    deletions=0,
                    changes=0,
                    omission_reason="generated",
                    summary_only=False,
                    unknown_line_counts=False,
                ),
            ),
        ]
    )
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session)),
        allow_unscoped=True,
    )

    snapshots = asyncio.run(repository.get_run_diff(run_id))

    assert snapshots is not None
    assert [(snapshot.filename, snapshot.patch) for snapshot in snapshots] == [
        ("app/service.py", "diff --git a/app/service.py b/app/service.py"),
        ("generated.lock", None),
    ]
    assert session.statement is not None
    sql = str(session.statement.compile())
    assert "LEFT OUTER JOIN code_change_diffs" in sql
    assert "code_change_diffs.run_id = runs.id" in sql
    assert "ORDER BY code_change_diffs.filename ASC" in sql


def test_sqlalchemy_run_repository_reads_the_durable_diff_input_for_processing() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000001")
    code_change_id = UUID("00000000-0000-0000-0000-000000000002")
    session = FakeSession([(code_change_id, "a" * 40)])
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session)),
        allow_unscoped=True,
    )

    run_input = asyncio.run(repository.get_run_diff_input(run_id))

    assert run_input is not None
    assert run_input.code_change_id == code_change_id
    assert run_input.head_sha == "a" * 40
    assert session.statement is not None
    sql = str(session.statement.compile())
    assert "SELECT runs.code_change_id, runs.head_sha" in sql
    assert "WHERE runs.id =" in sql


def test_sqlalchemy_run_repository_reads_the_installation_scoped_vcs_locator() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000001")
    code_change_id = UUID("00000000-0000-0000-0000-000000000002")
    repository_id = UUID("00000000-0000-0000-0000-000000000003")
    session = FakeSession(
        [
            (
                code_change_id,
                repository_id,
                "a" * 40,
                "b" * 40,
                17,
                "octo/repo",
                7,
                "github",
                UUID(int=17),
                101,
                None,
            )
        ]
    )
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session)),
        allow_unscoped=True,
    )

    run_input = asyncio.run(repository.get_run_vcs_input(run_id))

    assert run_input is not None
    assert run_input.code_change_id == code_change_id
    assert run_input.repository_id == repository_id
    assert run_input.head_sha == "a" * 40
    assert run_input.base_sha == "b" * 40
    assert run_input.locator.installation_external_id == 17
    assert run_input.locator.repository_full_name == "octo/repo"
    assert run_input.locator.number == 7
    assert session.statement is not None
    sql = str(session.statement.compile())
    assert "FROM runs JOIN code_changes" in sql
    assert "JOIN repositories" in sql
    assert "JOIN provider_installations" in sql


def test_bitbucket_vcs_input_keeps_the_runs_pinned_target_branch() -> None:
    repository_uuid = UUID("11111111-1111-4111-8111-111111111111")
    session = FakeSession(
        [
            (
                UUID(int=2),
                UUID(int=3),
                "a" * 40,
                "b" * 40,
                17,
                "old/repo",
                7,
                "bitbucket",
                UUID(int=17),
                101,
                repository_uuid,
                "main",
            )
        ]
    )
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session)),
        allow_unscoped=True,
    )

    result = asyncio.run(repository.get_run_vcs_input(UUID(int=1)))

    assert result is not None
    assert result.base_sha == "b" * 40
    assert result.base_ref == "main"
    assert result.locator.repository_uuid == repository_uuid
    assert session.statement is not None
    assert "runs.base_ref" in str(session.statement.compile())


def test_sqlalchemy_run_repository_uses_snapshot_membership_for_an_immutable_file_key() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000001")
    repository_id = UUID("00000000-0000-0000-0000-000000000002")
    session = FakeSession([(repository_id, "a" * 40)])
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session)),
        allow_unscoped=True,
    )

    key = asyncio.run(repository.get_run_file_key(run_id, "app/service.py"))

    assert key is not None
    assert key.repository_id == repository_id
    assert key.blob_sha == "a" * 40
    assert session.statement is not None
    compiled = session.statement.compile()
    sql = str(compiled)
    assert "FROM runs JOIN code_changes" in sql
    assert sql.count("JOIN code_change_diffs") == 1
    assert "JOIN code_change_diffs" in sql
    assert "JOIN code_changes" in sql
    assert "code_change_diffs.blob_sha IS NOT NULL" in sql
    assert "code_change_diffs.run_id = runs.id" in sql
    assert "code_change_diffs.filename =" in sql
    assert "app/service.py" in compiled.params.values()


def test_sqlalchemy_run_repository_requires_scope_unless_allow_unscoped() -> None:
    session = FakeSession([])
    factory = cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session))
    with pytest.raises(ValueError, match="requires an AuthScope unless allow_unscoped=True"):
        SqlAlchemyRunRepository(factory)

    with pytest.raises(
        ValueError, match="Run authorization requires an AuthScope unless allow_unscoped=True"
    ):
        authorized_run(None, allow_unscoped=False)


def test_pull_request_queries_requires_scope_unless_allow_unscoped() -> None:
    from app.modules.reviews.infrastructure.pull_request_queries import SqlAlchemyPullRequestQueries

    session = FakeSession([])
    factory = cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session))
    with pytest.raises(ValueError, match="requires an AuthScope unless allow_unscoped=True"):
        SqlAlchemyPullRequestQueries(factory)


def test_repository_settings_store_requires_scope_unless_allow_unscoped() -> None:
    from app.modules.repositories.infrastructure.repository_settings import (
        SqlAlchemyRepositorySettingsStore,
        SqlAlchemyRepositorySettingsUnitOfWork,
        SqlAlchemyScopedCodeIndexEnabler,
        SqlAlchemyScopedCodeIndexPurger,
    )

    session = FakeSession([])
    factory = cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session))
    with pytest.raises(ValueError, match="requires an AuthScope unless allow_unscoped=True"):
        SqlAlchemyRepositorySettingsStore(cast(AsyncSession, session), None)
    with pytest.raises(ValueError, match="requires an AuthScope unless allow_unscoped=True"):
        SqlAlchemyRepositorySettingsUnitOfWork(factory, None)
    with pytest.raises(ValueError, match="requires an AuthScope unless allow_unscoped=True"):
        SqlAlchemyScopedCodeIndexPurger(cast(AsyncSession, session), None)
    with pytest.raises(ValueError, match="requires an AuthScope unless allow_unscoped=True"):
        SqlAlchemyScopedCodeIndexEnabler(cast(AsyncSession, session), None)


def test_sqlalchemy_run_repository_run_updated_at() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000001")
    updated_at = datetime(2026, 10, 7, 12, 34, 56, 123457, tzinfo=UTC)
    session = FakeSession([(updated_at,)])
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session)),
        allow_unscoped=True,
    )

    assert asyncio.run(repository.run_updated_at(run_id)) == updated_at
    assert session.statement is not None
    sql = str(session.statement.compile())
    assert sql.startswith("SELECT runs.updated_at")
    assert "WHERE runs.id =" in sql

    # Test not found
    empty_session = FakeSession([])
    empty_repo = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(empty_session)),
        allow_unscoped=True,
    )
    assert asyncio.run(empty_repo.run_updated_at(run_id)) is None


def test_sqlalchemy_run_repository_with_scope_correlates_repository_access() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000001")
    scope = AuthScope(user_id=42, workspace_ids=(UUID("00000000-0000-0000-0000-000000000099"),))
    session = FakeSession([(datetime(2026, 10, 7, tzinfo=UTC),)])
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session)),
        scope=scope,
    )

    assert asyncio.run(repository.run_updated_at(run_id)) == datetime(2026, 10, 7, tzinfo=UTC)
    assert session.statement is not None
    sql = str(session.statement.compile())
    assert "WHERE runs.id =" in sql
    assert "WHERE code_changes.id = runs.code_change_id" in sql
    assert "provider_installations.workspace_id IN" in sql


def test_sqlalchemy_run_repository_runs_updated_after_is_scoped_capped_and_oldest_first() -> None:
    older = (UUID(int=1), RunState.SUCCEEDED, datetime(2026, 10, 7, 12, tzinfo=UTC))
    newer = (UUID(int=2), RunState.RUNNING, datetime(2026, 10, 7, 13, tzinfo=UTC))
    scope = AuthScope(user_id=42, workspace_ids=(UUID("00000000-0000-0000-0000-000000000099"),))
    session = FakeSession([newer, older])  # the query reads newest first
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(session)),
        scope=scope,
    )

    changes = asyncio.run(repository.runs_updated_after(datetime(2026, 10, 7, tzinfo=UTC), 2))

    assert [(change.run_id, change.status, change.updated_at) for change in changes] == [
        (UUID(int=1), "succeeded", older[2]),
        (UUID(int=2), "running", newer[2]),
    ]
    assert session.statement is not None
    sql = str(session.statement.compile())
    assert "runs.updated_at > :updated_at_1" in sql
    assert "ORDER BY runs.updated_at DESC, runs.id DESC" in sql
    assert "LIMIT" in sql
    assert "WHERE code_changes.id = runs.code_change_id" in sql
    assert "provider_installations.workspace_id IN" in sql


def test_sqlalchemy_run_repository_writes_fail_fast_without_a_unit_of_work_session() -> None:
    repository = SqlAlchemyRunRepository(
        cast(async_sessionmaker[AsyncSession], FakeSessionFactory(FakeSession([]))),
        allow_unscoped=True,
    )

    with pytest.raises(RuntimeError, match="request_cancel"):
        asyncio.run(repository.request_cancel(UUID(int=1)))
    with pytest.raises(RuntimeError, match="store_diff_snapshots"):
        asyncio.run(repository.store_diff_snapshots(UUID(int=1), UUID(int=2), "a" * 40, []))


@pytest.mark.parametrize(
    (
        "pinned_cap",
        "pinned_threshold",
        "live_cap",
        "live_threshold",
        "expected_cap",
        "expected_threshold",
    ),
    [
        (None, None, 4, SeverityThreshold.CRITICAL, 4, "critical"),
        (3, SeverityThreshold.WARNING, 7, SeverityThreshold.CRITICAL, 3, "warning"),
        (None, None, 5, SeverityThreshold.WARNING, 5, "warning"),
    ],
)
@pytest.mark.parametrize("review_patch", [None, "", "@@ -1,1 +1,2 @@\n line1\n+added"])
def test_get_post_processing_input_returns_none_allowed_v2_rules_for_legacy_run(
    pinned_cap: int | None,
    pinned_threshold: SeverityThreshold | None,
    live_cap: int,
    live_threshold: SeverityThreshold,
    expected_cap: int,
    expected_threshold: str,
    review_patch: str | None,
) -> None:
    from app.modules.reviews.application.findings_post_processor import FindingsPostProcessor
    from app.modules.reviews.application.review_output import (
        ReviewFinding,
        ReviewOutput,
        ReviewSummary,
    )

    run_id = UUID(int=1)
    rules = [{"name": "Standard Rule"}]
    post_input_row = (
        rules,
        pinned_cap,
        pinned_threshold,
        live_cap,
        live_threshold,
        "c" * 40,
        "owner/repo",
        "github",
    )
    run_meta_row = ("c" * 40, "b" * 40, UUID(int=20), 7, "github")
    diff_row = SimpleNamespace(
        filename="app/main.py",
        # Valid unified diff: new-side line 2 is the added row (DiffMap anchoring #171).
        patch="@@ -1,1 +1,2 @@\n line1\n+added",
        blob_sha="d" * 40,
        status="modified",
        previous_filename=None,
        additions=1,
        deletions=0,
        changes=1,
        omission_reason=None,
        review_patch=review_patch,
        summary_only=False,
        unknown_line_counts=False,
    )

    class FakeScalarsResult:
        def __init__(self, items: list[Any]) -> None:
            self._items = items

        def all(self) -> list[Any]:
            return self._items

    class MultiExecuteResult:
        def __init__(
            self, *, rows: list[tuple[Any, ...]] | None = None, scalars: list[Any] | None = None
        ) -> None:
            self._rows = rows or []
            self._scalars = scalars or []

        def one_or_none(self) -> tuple[Any, ...] | None:
            return self._rows[0] if self._rows else None

        def scalars(self) -> FakeScalarsResult:
            return FakeScalarsResult(self._scalars)

        def all(self) -> list[tuple[Any, ...]]:
            return self._rows

    class MultiQueryFakeSession:
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, statement: Any) -> MultiExecuteResult:
            self.calls += 1
            if self.calls == 1:
                return MultiExecuteResult(rows=[post_input_row])
            if self.calls == 2:
                return MultiExecuteResult(scalars=[diff_row])
            if self.calls == 4:
                return MultiExecuteResult(rows=[run_meta_row])
            return MultiExecuteResult()

        async def scalar(self, statement: Any) -> Any:
            return None

    from app.modules.reviews.infrastructure.run_repository import (
        SqlAlchemyReviewOutputRepository,
    )

    session = MultiQueryFakeSession()
    repository = SqlAlchemyReviewOutputRepository(session=cast(AsyncSession, session))

    post_input = asyncio.run(repository.get_post_processing_input(run_id))
    assert post_input is not None
    assert post_input.diff_map is not None
    assert post_input.checked_paths == (
        frozenset() if review_patch is None else frozenset({"app/main.py"})
    )
    assert post_input.allowed_v2_rules is None
    assert post_input.repository_max_inline == expected_cap
    assert post_input.severity_threshold == expected_threshold

    # Verify that in legacy runs without verifier, unverified v2 names are nulled out.
    # Critical findings publish under every threshold above, so all three stay inline.
    findings = [
        ReviewFinding(
            path="app/main.py",
            line=2,
            start_line=None,
            title="Finding 1",
            body="Review finding text",
            suggestion=None,
            severity="critical",
            category="correctness",
            confidence=0.9,
            rule_name=".review/rules.md",
        ),
        ReviewFinding(
            path="app/main.py",
            line=2,
            start_line=None,
            title="Finding 2",
            body="Review finding text 2",
            suggestion=None,
            severity="critical",
            category="correctness",
            confidence=0.9,
            rule_name="AGENTS.md",
        ),
        ReviewFinding(
            path="app/main.py",
            line=2,
            start_line=None,
            title="Finding 3",
            body="Review finding text 3",
            suggestion=None,
            severity="critical",
            category="correctness",
            confidence=0.9,
            rule_name="service-defaults:fastapi",
        ),
    ]
    raw_output = ReviewOutput(
        findings=findings,
        summary=ReviewSummary(
            problem="No issues detected.", done_well="Good code structure.", effort="small"
        ),
    )
    processed = FindingsPostProcessor.from_default_patterns().process(
        raw_output,
        diff_map=post_input.diff_map,
        checked_paths=post_input.checked_paths,
        rule_names=post_input.rule_names,
        repository_max_inline=post_input.repository_max_inline,
        severity_threshold=post_input.severity_threshold,
        allowed_v2_rules=post_input.allowed_v2_rules,
    )
    assert len(processed.inline) == 3
    for item in processed.inline:
        assert item.finding.rule_name is None


def test_prompt_input_without_repository_settings_preserves_the_all_fallback() -> None:
    from app.modules.reviews.application.conventions import CachedConventions, GeneratedConventions
    from app.modules.reviews.infrastructure.review_prompt_repository import (
        SqlAlchemyReviewPromptRepository,
    )

    class PromptResult(FakeResult):
        def all(self) -> list[tuple[Any, ...]]:
            return []

    class MissingSettingsSession(FakeSession):
        async def execute(self, statement: Select[Any]) -> FakeResult:
            return PromptResult([("system", [], None, UUID(int=4), "review.system", 3, "github")])

    factory = FakeSessionFactory(MissingSettingsSession([]))
    repository = SqlAlchemyReviewPromptRepository(cast(async_sessionmaker[AsyncSession], factory))
    conventions = GeneratedConventions(
        CachedConventions(UUID(int=1), None, UUID(int=2), (), (), {}), None, True
    )
    result = asyncio.run(repository.get_review_prompt_input(UUID(int=3), conventions))
    assert result is not None
    assert result.severity_threshold == "all"


def test_sqlalchemy_run_repository_round_trips_unknown_line_counts_snapshots() -> None:
    from app.modules.reviews.application.get_run_diff import DiffSnapshot
    from app.modules.reviews.infrastructure.models import CodeChangeDiff

    run_id = UUID("00000000-0000-0000-0000-000000000001")
    code_change_id = UUID("00000000-0000-0000-0000-000000000002")
    installation_id = UUID("00000000-0000-0000-0000-000000000003")
    head_sha = "a" * 40
    run_row = SimpleNamespace(
        id=run_id,
        code_change_id=code_change_id,
        head_sha=head_sha,
        origin_provider_installation_id=installation_id,
        state=RunState.RUNNING,
        diff_snapshotted_at=None,
    )
    repo_row = SimpleNamespace(
        provider_installation_id=installation_id,
        installation_available=True,
    )
    inst_row = SimpleNamespace(id=installation_id, deleted_at=None, provider="gitlab")

    class StoreAndReadSession:
        def __init__(self) -> None:
            self.stored_rows: list[CodeChangeDiff] = []

        async def execute(self, statement: Select[Any]) -> Any:
            sql = str(statement.compile())
            if "FROM code_change_diffs" in sql or "LEFT OUTER JOIN code_change_diffs" in sql:
                rows = [(run_id, row) for row in self.stored_rows]
                return SimpleNamespace(all=lambda: rows)
            if "FOR UPDATE" in sql and "runs.id =" in sql:
                return SimpleNamespace(one_or_none=lambda: (run_row, repo_row, inst_row))
            return SimpleNamespace(one_or_none=lambda: None, all=list)

        def add_all(self, rows: list[CodeChangeDiff]) -> None:
            self.stored_rows.extend(rows)

        async def flush(self) -> None:
            return None

    session = StoreAndReadSession()
    repository = SqlAlchemyRunRepository(
        allow_unscoped=True,
        session=cast(AsyncSession, session),
    )
    input_snapshot = DiffSnapshot(
        filename="vendor/collapsed.go",
        patch=None,
        blob_sha="d" * 40,
        status="modified",
        omission_reason="missing_patch",
        unknown_line_counts=True,
    )

    stored = asyncio.run(
        repository.store_diff_snapshots(run_id, code_change_id, head_sha, [input_snapshot])
    )
    assert len(session.stored_rows) == 1
    assert session.stored_rows[0].unknown_line_counts is True
    assert stored[0].unknown_line_counts is True

    reloaded = asyncio.run(repository.get_run_diff(run_id))
    assert reloaded == [input_snapshot]
    assert reloaded is not None and reloaded[0].unknown_line_counts is True


def test_get_post_processing_input_forwards_pinned_incomplete_reasons_over_snapshot_heuristic() -> (
    None
):
    run_id = UUID(int=1)
    repository_id = UUID(int=20)
    head_sha = "c" * 40
    base_sha = "b" * 40
    post_input_row = (
        [{"name": "Rule"}],
        5,
        SeverityThreshold.WARNING,
        5,
        SeverityThreshold.WARNING,
        head_sha,
        "group/repo",
        "gitlab",
    )
    run_meta_row = (head_sha, base_sha, repository_id, 7, "gitlab")
    diff_row = SimpleNamespace(
        filename="vendor/lib.go",
        patch=None,
        blob_sha="d" * 40,
        status="modified",
        previous_filename=None,
        additions=0,
        deletions=0,
        changes=0,
        omission_reason=None,
        review_patch=None,
        summary_only=False,
        unknown_line_counts=True,
    )
    pinned_diff_map = diff_map_from_snapshots(
        snapshots=[
            DiffSnapshot(
                "vendor/lib.go",
                None,
                "d" * 40,
                "modified",
                additions=0,
                deletions=0,
                changes=0,
                unknown_line_counts=True,
            )
        ],
        provider=VcsProviderName.GITLAB,
        repository_id=repository_id,
        code_change_number=7,
        base_sha=base_sha,
        head_sha=head_sha,
        diff_old_sha=None,
        file_list_complete=False,
        incomplete_reasons=(IncompleteReason.FILE_COUNT_MISMATCH,),
    )
    context_row = (
        {"head_sha": head_sha},
        {
            "diff": {
                "digest": pinned_diff_map.digest,
                "diff_old_sha": None,
                "file_list_complete": False,
                "incomplete_reasons": ["file_count_mismatch"],
            },
            "coverage": {
                "version": 1,
                "head_sha": head_sha,
                "file_list_complete": False,
                "diff_digest": pinned_diff_map.digest,
            },
        },
        None,
    )

    class FakeScalarsResult:
        def __init__(self, items: list[Any]) -> None:
            self._items = items

        def all(self) -> list[Any]:
            return self._items

    class MultiExecuteResult:
        def __init__(
            self, *, rows: list[tuple[Any, ...]] | None = None, scalars: list[Any] | None = None
        ) -> None:
            self._rows = rows or []
            self._scalars = scalars or []

        def one_or_none(self) -> tuple[Any, ...] | None:
            return self._rows[0] if self._rows else None

        def scalars(self) -> FakeScalarsResult:
            return FakeScalarsResult(self._scalars)

        def all(self) -> list[tuple[Any, ...]]:
            return self._rows

    class MultiQueryFakeSession:
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, statement: Any) -> MultiExecuteResult:
            self.calls += 1
            if self.calls == 1:
                return MultiExecuteResult(rows=[post_input_row])
            if self.calls == 2:
                return MultiExecuteResult(scalars=[diff_row])
            if self.calls == 3:
                return MultiExecuteResult(rows=[context_row])
            if self.calls == 4:
                return MultiExecuteResult(rows=[run_meta_row])
            return MultiExecuteResult()

        async def scalar(self, statement: Any) -> Any:
            return None

    repository = SqlAlchemyReviewOutputRepository(
        session=cast(AsyncSession, MultiQueryFakeSession())
    )

    post_input = asyncio.run(repository.get_post_processing_input(run_id))

    assert post_input is not None
    assert post_input.diff_map is not None
    assert post_input.diff_map.file_list_complete is False
    assert post_input.diff_map.incomplete_reasons == (IncompleteReason.FILE_COUNT_MISMATCH,)
    assert post_input.diff_map.digest == pinned_diff_map.digest


@pytest.mark.parametrize(
    ("context_response", "expected_phrase"),
    [
        (
            {"status": "review", "degraded_error_codes": ["bitbucket_request_budget_exceeded"]},
            "Лимит запросов к Bitbucket",
        ),
        (
            {
                "error": {
                    "type": "BitbucketRunHttpError",
                    "code": "bitbucket_response_budget_exceeded",
                }
            },
            "Исчерпан бюджет ответов Bitbucket",
        ),
    ],
)
def test_get_post_processing_input_surfaces_bitbucket_budget_note_in_review_body(
    context_response: dict[str, object],
    expected_phrase: str,
) -> None:
    from app.modules.reviews.application.findings_post_processor import FindingsPostProcessor
    from app.modules.reviews.application.review_output import ReviewOutput, ReviewSummary
    from app.modules.reviews.infrastructure.run_repository import SqlAlchemyReviewOutputRepository

    run_id = UUID(int=1)
    post_input_row = (
        [{"name": "Rule"}],
        None,
        None,
        5,
        SeverityThreshold.WARNING,
        "c" * 40,
        "org/repo",
        "bitbucket",
    )
    run_meta_row = ("c" * 40, "b" * 40, UUID(int=20), 7, "bitbucket")
    diff_row = SimpleNamespace(
        filename="app/main.py",
        patch="@@ -1,1 +1,2 @@\n line1\n+added",
        blob_sha="d" * 40,
        status="modified",
        previous_filename=None,
        additions=1,
        deletions=0,
        changes=1,
        omission_reason=None,
        review_patch="@@ -1,1 +1,2 @@\n line1\n+added",
        summary_only=False,
        unknown_line_counts=False,
    )

    class _ScalarsResult:
        def __init__(self, items: list[Any]) -> None:
            self._items = items

        def all(self) -> list[Any]:
            return self._items

    class _MultiResult:
        def __init__(
            self, *, rows: list[tuple[Any, ...]] | None = None, scalars: list[Any] | None = None
        ) -> None:
            self._rows = rows or []
            self._scalars = scalars or []

        def one_or_none(self) -> tuple[Any, ...] | None:
            return self._rows[0] if self._rows else None

        def scalars(self) -> _ScalarsResult:
            return _ScalarsResult(self._scalars)

    class _RepoSession:
        def __init__(self) -> None:
            self.calls = 0

        async def execute(self, statement: Any) -> _MultiResult:
            self.calls += 1
            if self.calls == 1:
                return _MultiResult(rows=[post_input_row])
            if self.calls == 2:
                return _MultiResult(scalars=[diff_row])
            if self.calls == 3:
                return _MultiResult(rows=[({"head_sha": "b" * 40}, context_response, None)])
            if self.calls == 4:
                return _MultiResult(rows=[run_meta_row])
            return _MultiResult()

    repo = SqlAlchemyReviewOutputRepository(session=cast(AsyncSession, _RepoSession()))
    post_input = asyncio.run(repo.get_post_processing_input(run_id))
    assert post_input is not None
    assert post_input.context_degradation_note is not None
    assert expected_phrase in post_input.context_degradation_note

    processed = FindingsPostProcessor.from_default_patterns().process(
        ReviewOutput(
            findings=[],
            summary=ReviewSummary(
                problem="Проблем не обнаружено.",
                done_well="Изменения локальны.",
                effort="small",
            ),
        ),
        diff_map=post_input.diff_map,
        checked_paths=post_input.checked_paths,
        rule_names=post_input.rule_names,
        context_degradation_note=post_input.context_degradation_note,
    )
    assert "**Ограничение контекста:**" in processed.review_body
    assert expected_phrase in processed.review_body
