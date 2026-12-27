"""End-to-end PostgreSQL tests for #447 Part 3: GitLab skip notes and Bitbucket status."""

from __future__ import annotations

import asyncio
import json
import os
from functools import partial
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import Connection, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from alembic import command
from app.modules.integrations.bitbucket.infrastructure.connection_store import (
    SqlAlchemyBitbucketConnectionStore,
)
from app.modules.integrations.bitbucket.infrastructure.credential_cipher import (
    BitbucketCredentialCipher,
    CredentialContext,
    CredentialPurpose,
)
from app.modules.integrations.bitbucket.infrastructure.request_credentials import (
    BitbucketRequestCredentials,
    SqlAlchemyBitbucketTargetReader,
)
from app.modules.reviews.application.bitbucket_status_intents import BitbucketStatusIntents
from app.modules.reviews.application.check_runs import failure_reason
from app.modules.reviews.application.gitlab_skip_notes import gitlab_skip_note_marker
from app.modules.reviews.application.handle_review_run import (
    ClaimedAttempt,
    DeliveryOutcome,
    HandleReviewRun,
    ProviderStatusNotifiers,
)
from app.modules.reviews.application.try_enqueue_webhook_run import PendingRunMessage
from app.modules.reviews.infrastructure.bitbucket_ci import (
    BitbucketBuildStatusPublisher,
    SqlAlchemyBitbucketStatusSource,
    SqlAlchemyRunProvider,
)
from app.modules.reviews.infrastructure.bitbucket_status_ledger import (
    SqlAlchemyBitbucketStatusUnitOfWork,
)
from app.modules.reviews.infrastructure.gitlab_skip_notes import SqlAlchemyGitLabSkipNotePublisher
from app.modules.reviews.infrastructure.run_lifecycle_store import SqlAlchemyRunLifecycleUnitOfWork
from tests.bitbucket_connection_postgres_support import _config
from tests.gitlab_projection_support import rig, seed_run
from tests.gitlab_publication_support import installed, seed_change, versions, wire

pytest_plugins = (
    "tests.gitlab_projection_support",
    "tests.bitbucket_connection_postgres_support",
)
pytestmark = pytest.mark.integration

HEAD = "a" * 40
BASE = "b" * 40
STALE_HEAD = "d" * 40


class _UnusedRetryQueue:
    async def publish_retry(self, message: PendingRunMessage, delay_key: str) -> None:
        raise AssertionError("title-keyword skip must not schedule retries")


async def _fail_pipeline(_claimed: ClaimedAttempt) -> bool:
    raise AssertionError("title-keyword skip must not execute the pipeline")


async def _assert_no_open_transaction(database_url: str, schema: str) -> None:
    observer = create_async_engine(
        database_url,
        connect_args={"options": f"-csearch_path={schema}"},
        poolclass=NullPool,
    )
    try:
        async with observer.connect() as conn:
            await conn.execute(text("SELECT pg_stat_clear_snapshot()"))
            rows = (
                await conn.execute(
                    text(
                        "SELECT xact_start FROM pg_stat_activity "
                        "WHERE datname = current_database() "
                        "AND pid <> pg_backend_pid() "
                        "AND backend_type = 'client backend' "
                        "AND xact_start IS NOT NULL"
                    )
                )
            ).all()
            assert rows == [], f"open transaction during provider HTTP call: {rows}"
    finally:
        await observer.dispose()


def test_gitlab_skip_note_end_to_end_postgres(
    authority_database: tuple[str, str, UUID],
) -> None:
    database_url, schema, _ = authority_database

    async def scenario() -> None:
        async with rig(authority_database) as fixture:
            target = await fixture.seed()
            change = await seed_change(fixture, target.repository_id)
            async with fixture.sessions.begin() as session:
                await session.execute(
                    text(
                        "UPDATE repositories SET enabled=true, installation_available=true, "
                        "skip_title_keywords=:keywords WHERE id=:repo"
                    ),
                    {"keywords": ["WIP", "draft"], "repo": target.repository_id},
                )
                await session.execute(
                    text(
                        "UPDATE code_changes SET head_sha=:head, "
                        "title='[WIP] Secret internal codename' WHERE id=:id"
                    ),
                    {"head": HEAD, "id": change},
                )

            discussions: list[dict[str, Any]] = []
            posted: list[str] = []
            versions_head = HEAD
            fail_post = False

            async def external(request: httpx.Request) -> httpx.Response:
                await _assert_no_open_transaction(database_url, schema)
                if request.url.path.endswith("/versions"):
                    data = versions()
                    data[0]["head_commit_sha"] = versions_head
                    return wire(200, data)
                if request.method == "GET" and request.url.path.endswith("/discussions"):
                    return wire(200, discussions, **{"X-Total": str(len(discussions))})
                if request.method == "POST" and request.url.path.endswith("/discussions"):
                    if fail_post:
                        return wire(500, {"message": "provider down"})
                    payload = json.loads(request.content)
                    body = str(payload["body"])
                    posted.append(body)
                    note_id = len(posted)
                    discussions.append(
                        {"id": f"d-{note_id}", "notes": [{"id": note_id, "body": body}]}
                    )
                    return wire(201, {"id": f"d-{note_id}", "notes": [{"id": note_id}]})
                return wire(500, {"message": "unexpected"})

            lifecycle = partial(SqlAlchemyRunLifecycleUnitOfWork, fixture.sessions)
            skip_notes = SqlAlchemyGitLabSkipNotePublisher(
                uow_factory=lifecycle,
                publications=installed(fixture, external),
            )
            handler = HandleReviewRun(
                uow_factory=lifecycle,
                pipeline=_fail_pipeline,
                retry_queue=_UnusedRetryQueue(),
                check_runs=None,
                worker_id="w-gitlab",
                provider_notifiers=ProviderStatusNotifiers(gitlab_skip_notes=skip_notes),
            )

            async def enqueue_webhook_run(previous_id: UUID | None = None) -> UUID:
                if previous_id is not None:
                    async with fixture.sessions.begin() as session:
                        await session.execute(
                            text(
                                "UPDATE runs SET state='queued', error_code=NULL, "
                                "error_message=NULL, finished_at=NULL WHERE id=:id"
                            ),
                            {"id": previous_id},
                        )
                    return previous_id
                run_id = await seed_run(
                    fixture, target, change, state="queued", attempt=0, head=HEAD
                )
                async with fixture.sessions.begin() as session:
                    await session.execute(
                        text("UPDATE runs SET trigger='webhook' WHERE id=:id"),
                        {"id": run_id},
                    )
                return run_id

            # 1. First skip posts one note with keyword only (never MR title).
            run1 = await enqueue_webhook_run()
            assert await handler.execute(run1) is DeliveryOutcome.ACK
            async with fixture.sessions() as session:
                row1 = (
                    await session.execute(
                        text("SELECT state, error_code, error_message FROM runs WHERE id=:id"),
                        {"id": run1},
                    )
                ).one()
            assert tuple(row1) == ("skipped", "title_keyword_matched", "WIP")
            assert len(posted) == 1
            assert failure_reason("title_keyword_matched", "WIP") in posted[0]
            assert gitlab_skip_note_marker("WIP") in posted[0]
            assert "Secret internal codename" not in posted[0]

            # 2. Same keyword with different casing does not post a second note.
            async with fixture.sessions.begin() as session:
                await session.execute(
                    text("UPDATE repositories SET skip_title_keywords=:kw WHERE id=:repo"),
                    {"kw": ["wip"], "repo": target.repository_id},
                )
            run2 = await enqueue_webhook_run(run1)
            assert await handler.execute(run2) is DeliveryOutcome.ACK
            assert len(posted) == 1

            # 3. Different keyword posts a second note.
            async with fixture.sessions.begin() as session:
                await session.execute(
                    text("UPDATE repositories SET skip_title_keywords=:kw WHERE id=:repo"),
                    {"kw": ["draft"], "repo": target.repository_id},
                )
                await session.execute(
                    text("UPDATE code_changes SET title='draft: secret two' WHERE id=:id"),
                    {"id": change},
                )
            run3 = await enqueue_webhook_run(run2)
            assert await handler.execute(run3) is DeliveryOutcome.ACK
            assert len(posted) == 2
            assert gitlab_skip_note_marker("draft") in posted[1]
            assert "secret two" not in posted[1]

            # 4. Provider 500 leaves Run skipped.
            async with fixture.sessions.begin() as session:
                await session.execute(
                    text("UPDATE repositories SET skip_title_keywords=:kw WHERE id=:repo"),
                    {"kw": ["hold"], "repo": target.repository_id},
                )
                await session.execute(
                    text("UPDATE code_changes SET title='hold: outage' WHERE id=:id"),
                    {"id": change},
                )
            fail_post = True
            run4 = await enqueue_webhook_run(run3)
            assert await handler.execute(run4) is DeliveryOutcome.ACK
            async with fixture.sessions() as session:
                state4 = await session.scalar(
                    text("SELECT state FROM runs WHERE id=:id"), {"id": run4}
                )
            assert state4 == "skipped"
            assert len(posted) == 2

            # 5. Stale remote head posts no note and leaves Run skipped.
            fail_post = False
            versions_head = STALE_HEAD
            run5 = await enqueue_webhook_run(run4)
            assert await handler.execute(run5) is DeliveryOutcome.ACK
            async with fixture.sessions() as session:
                state5 = await session.scalar(
                    text("SELECT state FROM runs WHERE id=:id"), {"id": run5}
                )
            assert state5 == "skipped"
            assert len(posted) == 2

    asyncio.run(scenario())


def test_bitbucket_title_skip_status_end_to_end_postgres(
    bitbucket_connection_schema: Connection,
) -> None:
    db = bitbucket_connection_schema
    command.upgrade(_config(db), "head")
    workspace = UUID("11111111-1111-4111-8111-111111111111")
    remote_repo = UUID("22222222-2222-4222-8222-222222222222")
    installation, remote_workspace = (uuid4() for _ in range(2))
    change, rule, prompt, run_id = (uuid4() for _ in range(4))
    db.execute(
        text("INSERT INTO workspaces (id,name,daily_budget_usd) VALUES (:id,'test',7)"),
        {"id": workspace},
    )
    db.commit()
    schema = str(db.scalar(text("SELECT current_schema()")))
    url = make_url(os.environ["TEST_DATABASE_URL"]).set(drivername="postgresql+psycopg_async")
    engine = create_async_engine(
        url,
        connect_args={"options": f"-csearch_path={schema}"},
        pool_size=1,
        max_overflow=0,
        pool_timeout=1,
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    cipher = BitbucketCredentialCipher(active_key_id="test", keys={"test": b"k" * 32})

    async def scenario() -> None:
        try:
            async with sessions.begin() as session:
                store = SqlAlchemyBitbucketConnectionStore(session)
                await store.create_connection(
                    workspace_id=workspace,
                    installation_id=installation,
                    bitbucket_workspace_uuid=remote_workspace,
                    token=cipher.encrypt(
                        "status-token",
                        context=CredentialContext(installation, workspace),
                        purpose=CredentialPurpose.TOKEN,
                    ),
                )
                repository, _ = await store.bind_repository(
                    workspace_id=workspace,
                    installation_id=installation,
                    repository_uuid=remote_repo,
                    full_name="team/repo",
                    default_branch="main",
                    web_url="https://bitbucket.org/team/repo",
                )
                await store.set_repository_webhook_secret(
                    workspace_id=workspace,
                    installation_id=installation,
                    repository_id=repository,
                    secret=cipher.encrypt(
                        "s" * 40,
                        context=CredentialContext(installation, workspace, repository),
                        purpose=CredentialPurpose.WEBHOOK_SECRET,
                    ),
                )
                await session.execute(
                    text(
                        "UPDATE repositories SET enabled=true, installation_available=true, "
                        "skip_title_keywords=:kw WHERE id=:repo"
                    ),
                    {"kw": ["WIP"], "repo": repository},
                )
                await session.execute(
                    text(
                        "INSERT INTO prompt_versions (id,key,version,content,checksum,is_active) "
                        "VALUES (:id,'review.system',1,'prompt',:checksum,true)"
                    ),
                    {"id": prompt, "checksum": "c" * 64},
                )
                await session.execute(
                    text(
                        "INSERT INTO rule_versions "
                        "(id,repository_id,version,rules,checksum,is_active) "
                        "VALUES (:id,:repo,1,'[]'::jsonb,:checksum,true)"
                    ),
                    {"id": rule, "repo": repository, "checksum": "d" * 64},
                )
                await session.execute(
                    text(
                        "INSERT INTO code_changes "
                        "(id,repository_id,external_id,external_number,title,source_branch,"
                        "target_branch,base_sha,head_sha,state,web_url) VALUES "
                        "(:id,:repo,7,7,'[WIP] Secret Bitbucket codename','feature/review',"
                        "'main',:base,:head,'open',:url)"
                    ),
                    {
                        "id": change,
                        "repo": repository,
                        "base": BASE,
                        "head": HEAD,
                        "url": "https://bitbucket.org/team/repo/pull-requests/7",
                    },
                )
                await session.execute(
                    text(
                        "INSERT INTO runs (id,code_change_id,origin_provider_installation_id,"
                        "base_sha,base_ref,head_sha,state,trigger,idempotency_key,engine,"
                        "rule_version_id,prompt_version_id,available_at) VALUES "
                        "(:id,:change,:installation,:base,'main',:head,'queued','webhook',"
                        ":key,'fast',:rule,:prompt,now())"
                    ),
                    {
                        "id": run_id,
                        "change": change,
                        "installation": installation,
                        "base": BASE,
                        "head": HEAD,
                        "key": "2" * 64,
                        "rule": rule,
                        "prompt": prompt,
                    },
                )
                await session.execute(
                    text(
                        "INSERT INTO bitbucket_run_origins "
                        "(run_id,workspace_id,provider_installation_id,repository_id,repository_uuid,"
                        "binding_generation,credential_generation,pr_number,head_sha) VALUES "
                        "(:run,:workspace,:installation,:repo,:remote,1,1,7,:head)"
                    ),
                    {
                        "run": run_id,
                        "workspace": workspace,
                        "installation": installation,
                        "repo": repository,
                        "remote": remote_repo,
                        "head": HEAD,
                    },
                )

            posted: list[dict[str, str]] = []

            async def respond(request: httpx.Request) -> httpx.Response:
                if request.method == "GET":
                    return httpx.Response(
                        200,
                        json={
                            "id": 7,
                            "state": "OPEN",
                            "source": {
                                "commit": {"hash": HEAD},
                                "branch": {"name": "feature/review"},
                                "repository": {"uuid": f"{{{remote_repo}}}"},
                            },
                            "destination": {
                                "branch": {"name": "main"},
                                "repository": {"uuid": f"{{{remote_repo}}}"},
                            },
                        },
                    )
                payload: dict[str, str] = json.loads(request.content)
                posted.append(payload)
                return httpx.Response(201, json=payload)

            reader = SqlAlchemyBitbucketTargetReader(sessions)
            source = SqlAlchemyBitbucketStatusSource(sessions)
            publisher = BitbucketBuildStatusPublisher(
                source,
                BitbucketRequestCredentials(reader, cipher),
                transport_factory=lambda: httpx.MockTransport(respond),
                ledger=BitbucketStatusIntents(
                    lambda: SqlAlchemyBitbucketStatusUnitOfWork(sessions)
                ),
                run_provider=SqlAlchemyRunProvider(sessions),
            )
            lifecycle = partial(SqlAlchemyRunLifecycleUnitOfWork, sessions)
            handler = HandleReviewRun(
                uow_factory=lifecycle,
                pipeline=_fail_pipeline,
                retry_queue=_UnusedRetryQueue(),
                check_runs=None,
                worker_id="w-bitbucket",
                provider_notifiers=ProviderStatusNotifiers(bitbucket_statuses=publisher),
                run_url=lambda _: "https://review.example/runs/bb-skip",
            )
            assert await handler.execute(run_id) is DeliveryOutcome.ACK
            snapshot = await source.current(run_id)
            assert snapshot is not None
            assert snapshot.state == "skipped"
            assert snapshot.error_code == "title_keyword_matched"
            assert snapshot.error_message == "WIP"
            assert len(posted) == 1
            assert posted[0]["state"] == "STOPPED"
            assert posted[0]["description"] == "AI review skipped: title keyword WIP"
            assert "Secret Bitbucket codename" not in json.dumps(posted[0])
        finally:
            await engine.dispose()

    asyncio.run(scenario())
