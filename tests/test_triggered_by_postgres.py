"""Nullable runs.triggered_by stays null until a writer sets it."""

from __future__ import annotations

import asyncio
import json
import os
import re
import selectors
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy import event as sa_event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from alembic import command
from app.modules.auth.application.scope import AuthScope
from app.modules.reviews.application.rerun_run import RerunOutcome, create_rerun
from app.modules.reviews.application.try_enqueue_webhook_run import (
    UNSET,
    PendingRunMessage,
    RunInsertCandidate,
    UnsetType,
)
from app.modules.reviews.infrastructure.rerun_store import SqlAlchemyRerunStore
from app.modules.reviews.infrastructure.run_repository import SqlAlchemyRunRepository
from app.modules.reviews.infrastructure.webhook_runs import SqlAlchemyWebhookRunStore
from tests.portal_postgres import (
    NOW,
    PR_NEW,
    PR_OPEN,
    RUN_ATTEMPTED,
    RUN_DONE,
    WS_A,
    Env,
    portal_schema,
)

pytestmark = pytest.mark.integration

_FRESH = UUID("00000000-0000-4000-8000-000000003104")
_COLUMN = (
    "SELECT count(*) FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND table_name = 'runs' "
    "AND column_name = 'triggered_by'"
)
_INDEXES = (
    "SELECT count(*) FROM pg_indexes "
    "WHERE schemaname = current_schema() AND tablename = 'webhook_events' "
    "AND indexname IN ('ix_webhook_events_pull_request_head', 'ix_webhook_events_push_after')"
)


@pytest.fixture
def triggered_by_env() -> Iterator[Env]:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip("set TEST_DATABASE_URL to run PostgreSQL integration tests")
    with portal_schema(database_url, None) as env:
        yield env


def test_triggered_by_is_null_without_a_writer_and_survives_downgrade(
    triggered_by_env: Env,
) -> None:
    async def exercise() -> None:
        engine = triggered_by_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        repository = SqlAlchemyRunRepository(factory, scope=AuthScope(42, (WS_A,)))
        try:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "INSERT INTO runs (id, code_change_id, base_sha, base_ref, head_sha, "
                        "state, trigger, idempotency_key, engine, rule_version_id, "
                        "prompt_version_id, available_at, attempt, created_at, "
                        "origin_provider_installation_id) "
                        "SELECT :fresh, code_change_id, base_sha, base_ref, head_sha, state, "
                        "'manual', :key, engine, rule_version_id, prompt_version_id, "
                        "available_at, attempt, created_at, origin_provider_installation_id "
                        "FROM runs WHERE id = :old"
                    ),
                    {"fresh": _FRESH, "key": "e" * 64, "old": RUN_DONE},
                )
            await _assert_unset(repository)
        finally:
            await engine.dispose()

        _downgrade_and_upgrade(triggered_by_env)

        engine = triggered_by_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        repository = SqlAlchemyRunRepository(factory, scope=AuthScope(42, (WS_A,)))
        try:
            await _assert_unset(repository)
        finally:
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


async def _assert_unset(repository: SqlAlchemyRunRepository) -> None:
    items = await repository.list_runs(status=None, repository="octo/a", cursor=None, limit=10)
    fresh = next(item for item in items if item.id == _FRESH)
    seeded = next(item for item in items if item.id == RUN_DONE)
    assert fresh.triggered_by is None
    assert seeded.triggered_by is None


def _downgrade_and_upgrade(env: Env) -> None:
    sync = create_engine(env.database_url)
    try:
        with sync.connect() as connection:
            connection.execute(text(f'SET search_path TO "{env.schema}"'))
            connection.commit()
            config = Config("alembic.ini")
            config.attributes["connection"] = connection
            command.downgrade(config, "20261026_0043")
            assert connection.scalar(text(_COLUMN)) == 0
            assert connection.scalar(text(_INDEXES)) == 0
            connection.commit()
            command.upgrade(config, "head")
            assert connection.scalar(text(_COLUMN)) == 1
            assert connection.scalar(text(_INDEXES)) == 2
            connection.commit()
    finally:
        sync.dispose()


def test_triggered_by_records_an_explicit_actor_or_the_push_author(
    triggered_by_env: Env,
) -> None:
    async def exercise() -> None:
        engine = triggered_by_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state = 'succeeded' WHERE id = :id"),
                    {"id": RUN_ATTEMPTED},
                )
                await _insert_actor(
                    session,
                    head="1" * 40,
                    triggered_by="dependabot[bot]",
                    events=(),
                )
                await _insert_actor(
                    session,
                    head="2" * 40,
                    triggered_by=None,
                    events=(("pull_request", "synchronize", {"sender": {"login": "someone"}}),),
                )
                await _insert_actor(
                    session,
                    head="3" * 40,
                    triggered_by=UNSET,
                    events=(("pull_request", "synchronize", {"sender": {"login": "pusher"}}),),
                )
                await _insert_actor(
                    session,
                    head="4" * 40,
                    triggered_by=UNSET,
                    events=(("check_suite", "completed", {"sender": {"login": "ci-bot"}}),),
                )
                await _insert_actor(
                    session,
                    head="5" * 40,
                    triggered_by=UNSET,
                    events=(("pull_request", "synchronize", None),),
                )
                await _insert_actor(
                    session,
                    head="6" * 40,
                    triggered_by=UNSET,
                    events=(
                        (
                            "push",
                            None,
                            {"sender": {"login": "real-pusher"}, "after": "6" * 40},
                        ),
                        (
                            "pull_request",
                            "opened",
                            {"sender": {"login": "opened-author"}},
                        ),
                    ),
                )
                await _insert_actor(
                    session,
                    head="7" * 40,
                    triggered_by=UNSET,
                    events=(("pull_request", "opened", {"sender": {"login": "opened-author"}}),),
                )
                await _insert_actor(
                    session,
                    head="8" * 40,
                    triggered_by=UNSET,
                    provider="gitlab",
                    events=(
                        ("push", None, {"sender": {"login": "real-pusher"}, "after": "8" * 40}),
                    ),
                )
        finally:
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_push_author_query_uses_both_sha_expression_indexes(triggered_by_env: Env) -> None:
    async def exercise() -> None:
        engine = triggered_by_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        captured: list[tuple[str, Any]] = []

        def capture(
            conn: object,
            cursor: object,
            statement: str,
            parameters: Any,
            context: object,
            executemany: bool,
        ) -> None:
            del conn, cursor, context, executemany
            if "FROM webhook_events" in statement and "UNION ALL" in statement:
                captured.append((statement, parameters))

        sa_event.listen(engine.sync_engine, "before_cursor_execute", capture)
        try:
            async with factory.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state = 'succeeded' WHERE code_change_id = :pr"),
                    {"pr": PR_NEW},
                )
                head = "9" * 40
                await session.execute(
                    text("UPDATE code_changes SET head_sha = :head WHERE id = :pr"),
                    {"head": head, "pr": PR_NEW},
                )
                store = SqlAlchemyWebhookRunStore(session)
                candidate = await store.lock_candidate(PR_NEW)
                assert isinstance(candidate, RunInsertCandidate)
                await session.execute(
                    text(
                        "INSERT INTO webhook_events (id, installation_external_id, delivery_id, "
                        "event, action, payload, received_at) "
                        "SELECT gen_random_uuid(), :installation, 'sync-noise-' || n, "
                        "'pull_request', 'synchronize', jsonb_build_object("
                        "'repository', jsonb_build_object('id', :repo), "
                        "'pull_request', jsonb_build_object('head', jsonb_build_object("
                        "'sha', lpad(n::text, 40, '0'))), "
                        "'sender', jsonb_build_object('login', 'noise')), "
                        "'2026-10-20T00:00:00Z'::timestamptz "
                        "FROM generate_series(1, 6000) AS n"
                    ),
                    {
                        "installation": candidate.ci.installation_external_id,
                        "repo": candidate.repository_external_id,
                    },
                )
                await session.execute(
                    text(
                        "INSERT INTO webhook_events (id, installation_external_id, delivery_id, "
                        "event, payload, received_at) "
                        "SELECT gen_random_uuid(), :installation, 'push-noise-' || n, "
                        "'push', jsonb_build_object('repository', jsonb_build_object("
                        "'id', :repo), 'after', lpad(n::text, 40, '0'), "
                        "'sender', jsonb_build_object('login', 'noise')), "
                        "'2026-10-20T00:00:00Z'::timestamptz "
                        "FROM generate_series(1, 2000) AS n"
                    ),
                    {
                        "installation": candidate.ci.installation_external_id,
                        "repo": candidate.repository_external_id,
                    },
                )
                for event_name, action, login in (
                    ("pull_request", "synchronize", "sync-author"),
                    ("push", None, "push-author"),
                ):
                    await session.execute(
                        text(
                            "INSERT INTO webhook_events (id, installation_external_id, "
                            "delivery_id, event, action, payload, received_at) "
                            "VALUES (:id, :installation, :delivery, :event, :action, "
                            "CAST(:payload AS jsonb), :received)"
                        ),
                        {
                            "id": uuid4(),
                            "installation": candidate.ci.installation_external_id,
                            "delivery": f"match-{event_name}",
                            "event": event_name,
                            "action": action,
                            "payload": json.dumps(
                                _delivery(
                                    candidate,
                                    head,
                                    {"sender": {"login": login}, "after": head},
                                )
                            ),
                            "received": NOW if event_name == "push" else NOW - timedelta(minutes=1),
                        },
                    )
                message = await store.insert_webhook_run(candidate, NOW, triggered_by=UNSET)
                assert isinstance(message, PendingRunMessage)
                assert (
                    await session.scalar(
                        text("SELECT triggered_by FROM runs WHERE id = :id"),
                        {"id": message.run_id},
                    )
                    == "push-author"
                )
                assert len(captured) == 1
                sql, parameters = captured[0]
                connection = await session.connection()
                explained = await connection.exec_driver_sql(
                    "EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON) " + sql,
                    cast(Any, parameters),
                )
                report = explained.scalar_one()[0]
                plan = report["Plan"]
                conditions = _index_conditions(plan)
                for index_name in (
                    "ix_webhook_events_pull_request_head",
                    "ix_webhook_events_push_after",
                ):
                    assert index_name in conditions
                    assert "#>>" in conditions[index_name]
                    assert head in conditions[index_name]

                generic_explained = await connection.exec_driver_sql(
                    "EXPLAIN (GENERIC_PLAN, FORMAT JSON) " + _to_generic_plan_sql(sql)
                )
                generic_plan = generic_explained.scalar_one()[0]["Plan"]
                generic_conditions = _index_conditions(generic_plan)
                for index_name in (
                    "ix_webhook_events_pull_request_head",
                    "ix_webhook_events_push_after",
                ):
                    assert index_name in generic_conditions
                    assert "#>>" in generic_conditions[index_name]
        finally:
            sa_event.remove(engine.sync_engine, "before_cursor_execute", capture)
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def _to_generic_plan_sql(sql: str) -> str:
    placeholders: dict[str, str] = {}

    def replace_param(match: re.Match[str]) -> str:
        name = match.group(1)
        if name not in placeholders:
            placeholders[name] = f"${len(placeholders) + 1}"
        return placeholders[name]

    return re.sub(r"%\(([^)]+)\)s", replace_param, sql)


def test_push_author_ignores_foreign_repo_or_installation_and_picks_latest_synchronize(
    triggered_by_env: Env,
) -> None:
    async def exercise() -> None:
        engine = triggered_by_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                await session.execute(
                    text("UPDATE runs SET state = 'succeeded' WHERE code_change_id = :pr"),
                    {"pr": PR_NEW},
                )
                store = SqlAlchemyWebhookRunStore(session)

                # Case 1: matching head SHA in another repository of the same installation.
                foreign_repo_head = "a" * 40
                await session.execute(
                    text("UPDATE code_changes SET head_sha = :head WHERE id = :pr"),
                    {"head": foreign_repo_head, "pr": PR_NEW},
                )
                candidate = await store.lock_candidate(PR_NEW)
                assert isinstance(candidate, RunInsertCandidate)
                await session.execute(
                    text(
                        "INSERT INTO webhook_events (id, installation_external_id, delivery_id, "
                        "event, action, payload, received_at) VALUES (:id, :installation, "
                        ":delivery, 'pull_request', 'synchronize', CAST(:payload AS jsonb), "
                        ":received)"
                    ),
                    {
                        "id": uuid4(),
                        "installation": candidate.ci.installation_external_id,
                        "delivery": "foreign-repo",
                        "payload": json.dumps(
                            {
                                "repository": {"id": candidate.repository_external_id + 999},
                                "pull_request": {"head": {"sha": foreign_repo_head}},
                                "sender": {"login": "foreign-repo-user"},
                            }
                        ),
                        "received": NOW,
                    },
                )
                msg_foreign_repo = await store.insert_webhook_run(
                    candidate, NOW, triggered_by=UNSET
                )
                assert isinstance(msg_foreign_repo, PendingRunMessage)
                assert (
                    await session.scalar(
                        text("SELECT triggered_by FROM runs WHERE id = :id"),
                        {"id": msg_foreign_repo.run_id},
                    )
                    is None
                )

                # Case 2: matching head SHA & repo ID in a different installation.
                await session.execute(
                    text("UPDATE runs SET state = 'succeeded' WHERE id = :id"),
                    {"id": msg_foreign_repo.run_id},
                )
                foreign_install_head = "b" * 40
                await session.execute(
                    text("UPDATE code_changes SET head_sha = :head WHERE id = :pr"),
                    {"head": foreign_install_head, "pr": PR_NEW},
                )
                candidate = await store.lock_candidate(PR_NEW)
                assert isinstance(candidate, RunInsertCandidate)
                await session.execute(
                    text(
                        "INSERT INTO webhook_events (id, installation_external_id, delivery_id, "
                        "event, action, payload, received_at) VALUES (:id, :installation, "
                        ":delivery, 'pull_request', 'synchronize', CAST(:payload AS jsonb), "
                        ":received)"
                    ),
                    {
                        "id": uuid4(),
                        "installation": candidate.ci.installation_external_id + 999,
                        "delivery": "foreign-installation",
                        "payload": json.dumps(
                            _delivery(
                                candidate,
                                foreign_install_head,
                                {"sender": {"login": "foreign-install-user"}},
                            )
                        ),
                        "received": NOW,
                    },
                )
                msg_foreign_install = await store.insert_webhook_run(
                    candidate, NOW, triggered_by=UNSET
                )
                assert isinstance(msg_foreign_install, PendingRunMessage)
                assert (
                    await session.scalar(
                        text("SELECT triggered_by FROM runs WHERE id = :id"),
                        {"id": msg_foreign_install.run_id},
                    )
                    is None
                )

                # Case 3: two synchronize receipts for the same head; latest received_at wins.
                await session.execute(
                    text("UPDATE runs SET state = 'succeeded' WHERE id = :id"),
                    {"id": msg_foreign_install.run_id},
                )
                latest_head = "c" * 40
                await session.execute(
                    text("UPDATE code_changes SET head_sha = :head WHERE id = :pr"),
                    {"head": latest_head, "pr": PR_NEW},
                )
                candidate = await store.lock_candidate(PR_NEW)
                assert isinstance(candidate, RunInsertCandidate)
                for delivery_id, login, offset_minutes in (
                    ("sync-older", "older-pusher", 5),
                    ("sync-newer", "newer-pusher", 1),
                ):
                    await session.execute(
                        text(
                            "INSERT INTO webhook_events (id, installation_external_id, "
                            "delivery_id, event, action, payload, received_at) VALUES "
                            "(:id, :installation, :delivery, 'pull_request', 'synchronize', "
                            "CAST(:payload AS jsonb), :received)"
                        ),
                        {
                            "id": uuid4(),
                            "installation": candidate.ci.installation_external_id,
                            "delivery": delivery_id,
                            "payload": json.dumps(
                                _delivery(
                                    candidate,
                                    latest_head,
                                    {"sender": {"login": login}},
                                )
                            ),
                            "received": NOW - timedelta(minutes=offset_minutes),
                        },
                    )
                msg_latest = await store.insert_webhook_run(candidate, NOW, triggered_by=UNSET)
                assert isinstance(msg_latest, PendingRunMessage)
                assert (
                    await session.scalar(
                        text("SELECT triggered_by FROM runs WHERE id = :id"),
                        {"id": msg_latest.run_id},
                    )
                    == "newer-pusher"
                )
        finally:
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def test_run_repository_reads_non_null_triggered_by_in_list_and_detail(
    triggered_by_env: Env,
) -> None:
    async def exercise() -> None:
        engine = triggered_by_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        repository = SqlAlchemyRunRepository(factory, scope=AuthScope(42, (WS_A,)))
        try:
            async with factory.begin() as session:
                await session.execute(
                    text("UPDATE runs SET triggered_by = 'octocat' WHERE id = :id"),
                    {"id": RUN_DONE},
                )

            items = await repository.list_runs(
                status=None, repository="octo/a", cursor=None, limit=10
            )
            done_item = next(item for item in items if item.id == RUN_DONE)
            attempted_item = next(item for item in items if item.id == RUN_ATTEMPTED)
            done_detail = await repository.get_run(RUN_DONE)
            attempted_detail = await repository.get_run(RUN_ATTEMPTED)

            assert done_item.triggered_by == "octocat"
            assert attempted_item.triggered_by is None
            assert done_detail is not None and done_detail.triggered_by == "octocat"
            assert attempted_detail is not None and attempted_detail.triggered_by is None
        finally:
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


def _index_conditions(node: dict[str, Any]) -> dict[str, str]:
    found = {}
    if "Index Name" in node and "Index Cond" in node:
        found[str(node["Index Name"])] = str(node["Index Cond"])
    for child in node.get("Plans", []):
        found.update(_index_conditions(child))
    return found


async def _insert_actor(
    session: AsyncSession,
    *,
    head: str,
    triggered_by: str | None | UnsetType,
    events: tuple[tuple[str, str | None, dict[str, object] | None], ...],
    provider: str = "github",
) -> None:
    await session.execute(
        text("UPDATE runs SET state = 'succeeded' WHERE code_change_id = :pr AND state = 'queued'"),
        {"pr": PR_NEW},
    )
    await session.execute(
        text("UPDATE code_changes SET head_sha = :head WHERE id = :pr"),
        {"head": head, "pr": PR_NEW},
    )
    store = SqlAlchemyWebhookRunStore(session)
    locked = await store.lock_candidate(PR_NEW)
    assert isinstance(locked, RunInsertCandidate)
    candidate = locked if provider == "github" else replace(locked, provider=provider)
    for index, (event, action, body) in enumerate(events):
        await session.execute(
            text(
                "INSERT INTO webhook_events (id, installation_external_id, delivery_id, event, "
                "action, payload, payload_s3_ref, received_at) VALUES (:id, :installation, "
                ":delivery, :event, :action, CAST(:payload AS jsonb), :ref, :received)"
            ),
            {
                "id": uuid4(),
                "installation": candidate.ci.installation_external_id,
                "delivery": f"{head}-{index}",
                "event": event,
                "action": action,
                "payload": None if body is None else json.dumps(_delivery(candidate, head, body)),
                "ref": None if body is not None else "s3://receipts/head",
                "received": NOW - timedelta(minutes=index),
            },
        )
    message = await store.insert_webhook_run(candidate, NOW, triggered_by=triggered_by)
    assert isinstance(message, PendingRunMessage)
    stored = await session.scalar(
        text("SELECT triggered_by FROM runs WHERE id = :id"),
        {"id": message.run_id},
    )
    expected = {
        "1" * 40: "dependabot[bot]",
        "2" * 40: None,
        "3" * 40: "pusher",
        "4" * 40: None,
        "5" * 40: None,
        "6" * 40: "real-pusher",
        "7" * 40: None,
        "8" * 40: None,
    }[head]
    assert stored == expected


def test_rerun_stores_the_portal_login_and_leaves_the_webhook_row_alone(
    triggered_by_env: Env,
) -> None:
    async def exercise() -> None:
        engine = triggered_by_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                await session.execute(
                    text("UPDATE github_user_profiles SET login = 'octocat' WHERE id = 42")
                )
                await session.execute(
                    text("UPDATE runs SET triggered_by = 'pusher' WHERE id = :id"),
                    {"id": RUN_DONE},
                )
                created = await create_rerun(
                    SqlAlchemyRerunStore(session, AuthScope(42, (WS_A,))), RUN_DONE, NOW
                )
                assert created.outcome is RerunOutcome.CREATED
                assert created.message is not None
                assert await _rerun_actor(session, created.message.run_id) == (
                    "rerun",
                    "octocat",
                )
                assert await _rerun_actor(session, RUN_DONE) == ("webhook", "pusher")

                await session.execute(
                    text("UPDATE runs SET state = 'succeeded' WHERE id = :id"),
                    {"id": created.message.run_id},
                )
                candidate = await SqlAlchemyWebhookRunStore(session).lock_candidate(PR_OPEN)
                assert isinstance(candidate, RunInsertCandidate)
                missing = await SqlAlchemyRerunStore(session, AuthScope(99, (WS_A,))).insert_rerun(
                    candidate, PR_OPEN, NOW
                )
                assert await _rerun_actor(session, missing.run_id) == ("rerun", None)
                await session.execute(
                    text("UPDATE runs SET state = 'succeeded' WHERE id = :id"),
                    {"id": missing.run_id},
                )
                unscoped = await SqlAlchemyRerunStore(session, allow_unscoped=True).insert_rerun(
                    candidate, PR_OPEN, NOW
                )
                assert await _rerun_actor(session, unscoped.run_id) == ("rerun", None)
                assert await _rerun_actor(session, RUN_DONE) == ("webhook", "pusher")
        finally:
            await engine.dispose()

    asyncio.run(
        exercise(),
        loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
    )


async def _rerun_actor(session: AsyncSession, run_id: UUID) -> tuple[str, str | None]:
    row = (
        await session.execute(
            text("SELECT trigger, triggered_by FROM runs WHERE id = :id"),
            {"id": run_id},
        )
    ).one()
    trigger, login = row
    assert isinstance(trigger, str)
    assert login is None or isinstance(login, str)
    return trigger, login


def _delivery(
    candidate: RunInsertCandidate, head: str, body: dict[str, object]
) -> dict[str, object]:
    return {
        "repository": {"id": candidate.repository_external_id},
        "pull_request": {"head": {"sha": head}},
        **body,
    }
