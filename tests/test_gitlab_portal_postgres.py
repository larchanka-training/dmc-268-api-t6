"""Real PostgreSQL tests for workspace-scoped GitLab portal connections (#375)."""

from __future__ import annotations

import os
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from alembic import command
from app.modules.auth.application.scope import AuthScope
from app.modules.integrations.gitlab.application.authenticate_webhook import (
    AuthenticateGitLabWebhook,
    GitLabWebhookAuthStatus,
)
from app.modules.integrations.gitlab.application.manage_connection import (
    GitLabManagementError,
    GitLabOriginPolicy,
)
from app.modules.integrations.gitlab.application.portal_connections import (
    DEFAULT_GITLAB_ORIGIN,
    DiscoveredGitLabProjectPage,
    GitLabProjectHookManager,
    ManageGitLabPortalConnections,
)
from app.modules.integrations.gitlab.infrastructure.connection_store import (
    CredentialCipherAdapter,
    SqlAlchemyGitLabManagementUnitOfWork,
)
from app.modules.integrations.gitlab.infrastructure.credential_cipher import (
    CredentialCipher,
    generate_webhook_secret,
)
from app.modules.integrations.gitlab.infrastructure.webhook_auth import (
    GitLabWebhookSecretVerifierAdapter,
    SqlAlchemyGitLabWebhookAuthReader,
)
from app.modules.repositories.application.installation_repositories import RepositorySnapshot
from app.modules.repositories.application.onboard_repository import load_default_rule_sets
from app.modules.repositories.application.repository_settings import ListRepositories
from app.modules.repositories.application.sync_installation_repositories import (
    RepositoryOnboardingInput,
)
from app.modules.repositories.infrastructure.repository_settings import (
    SqlAlchemyRepositorySettingsUnitOfWork,
)

pytestmark = pytest.mark.integration
_TOKEN = "synthetic-pg-integration-token-12345"


class _StubProjects:
    def __init__(self, *, denied_tokens: frozenset[str] = frozenset()) -> None:
        self._denied_tokens = denied_tokens

    async def authenticate(self, *, origin: str, token: str) -> None:
        return None

    async def verify_project_membership(self, *, origin: str, token: str, project_id: int) -> None:
        if token in self._denied_tokens:
            raise GitLabManagementError("project_access_denied")

    async def fetch_project(
        self, *, origin: str, token: str, project_id: int
    ) -> RepositoryOnboardingInput:
        return RepositoryOnboardingInput(
            RepositorySnapshot(
                project_id,
                f"group/project-{project_id}",
                "main",
                f"{origin}/group/project-{project_id}",
            ),
            {"Python": 10000},
        )

    async def list_projects(
        self, *, origin: str, token: str, page: int = 1, per_page: int = 100
    ) -> DiscoveredGitLabProjectPage:
        return DiscoveredGitLabProjectPage((), None)


@pytest.fixture
def portal_pg() -> Iterator[tuple[str, str, UUID, UUID]]:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip("set TEST_DATABASE_URL to run PostgreSQL integration tests")
    schema = f"test_gitlab_portal_{uuid4().hex}"
    ws_a = uuid4()
    ws_b = uuid4()
    engine = create_engine(database_url, hide_parameters=True)
    try:
        with engine.connect() as conn:
            conn.execute(CreateSchema(schema))
            conn.execute(text(f'SET search_path TO "{schema}"'))
            conn.commit()
            cfg = Config("alembic.ini")
            cfg.attributes["connection"] = conn
            command.upgrade(cfg, "head")
            conn.execute(
                text(
                    "INSERT INTO workspaces (id, name, daily_budget_usd) "
                    "VALUES (:a, 'workspace-a', 7), (:b, 'workspace-b', 7)"
                ),
                {"a": str(ws_a), "b": str(ws_b)},
            )
            conn.execute(
                text(
                    "INSERT INTO github_user_workspace_access (github_user_id, workspace_id) "
                    "VALUES (1, :a), (2, :b)"
                ),
                {"a": str(ws_a), "b": str(ws_b)},
            )
            conn.execute(
                text(
                    "INSERT INTO prompt_versions (id, key, version, content, checksum, is_active) "
                    "VALUES (:id, 'review.system', 1, 'prompt', :checksum, true)"
                ),
                {"id": str(uuid4()), "checksum": "0" * 64},
            )
            conn.commit()
        yield database_url, schema, ws_a, ws_b
    finally:
        with engine.connect() as conn:
            conn.execute(text("SET search_path TO public"))
            conn.execute(DropSchema(schema, cascade=True))
            conn.commit()
        engine.dispose()


class _StubHooks:
    def __init__(self, *, hook_id: int | None = None, delete_ok: bool = True) -> None:
        self.hook_id = hook_id
        self.delete_ok = delete_ok
        self.created: list[int] = []
        self.deleted: list[tuple[int, int]] = []

    async def create_project_hook(
        self, *, origin: str, token: str, project_id: int, url: str, secret: str
    ) -> int | None:
        self.created.append(project_id)
        return self.hook_id

    async def delete_project_hook(
        self, *, origin: str, token: str, project_id: int, hook_id: int
    ) -> bool:
        self.deleted.append((project_id, hook_id))
        return self.delete_ok


def _make_service(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    hooks: GitLabProjectHookManager | None = None,
    projects: _StubProjects | None = None,
) -> ManageGitLabPortalConnections:
    codec = CredentialCipherAdapter(CredentialCipher(active_key_id="k1", keys={"k1": b"k" * 32}))
    rules = load_default_rule_sets(Path(__file__).resolve().parents[1] / "review" / "rules")
    uow_factory = partial(SqlAlchemyGitLabManagementUnitOfWork, session_factory)
    return ManageGitLabPortalConnections(
        management_uow_factory=uow_factory,
        portal_uow_factory=uow_factory,
        codec=codec,
        projects=projects or _StubProjects(),
        origin_policy=GitLabOriginPolicy(frozenset({DEFAULT_GITLAB_ORIGIN})),
        rule_sets=rules,
        webhook_base_url="https://api.example.test",
        secret_factory=generate_webhook_secret,
        hooks=hooks,
    )


@pytest.mark.anyio
async def test_portal_connect_status_isolation_revoke_and_reconnect(
    portal_pg: tuple[str, str, UUID, UUID],
) -> None:
    database_url, schema, ws_a, ws_b = portal_pg
    async_engine = create_async_engine(
        database_url,
        hide_parameters=True,
        connect_args={"options": f"-csearch_path={schema}"},
    )
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)
    try:
        service = _make_service(sessions)
        scope_a = AuthScope(user_id=1, workspace_ids=(ws_a,))
        scope_b = AuthScope(user_id=2, workspace_ids=(ws_b,))

        conn_a = await service.connect(
            scope=scope_a, workspace_id=ws_a, token=_TOKEN, project_id=101
        )
        conn_b = await service.connect(
            scope=scope_b, workspace_id=ws_b, token=_TOKEN, project_id=202
        )
        assert conn_a.status == "awaiting_webhook"
        assert conn_a.intake_enabled is True

        # Repo is visible in ListRepositories with provider="gitlab".
        repo_list = await ListRepositories(
            partial(SqlAlchemyRepositorySettingsUnitOfWork, sessions, scope_a)
        ).execute()
        assert any(
            item.id == conn_a.repository_id and item.provider == "gitlab" for item in repo_list
        )

        # Workspace A sees only its own connection, never B's.
        listed_a = await service.list_connections(scope=scope_a, workspace_id=ws_a)
        assert [item.installation_id for item in listed_a] == [conn_a.installation_id]
        assert listed_a[0].status == "awaiting_webhook"

        # Workspace A cannot revoke workspace B's connection.
        with pytest.raises(GitLabManagementError) as exc:
            await service.disconnect(
                scope=scope_a, workspace_id=ws_a, installation_id=conn_b.installation_id
            )
        assert exc.value.code == "connection_not_found"

        # Insert a durable webhook receipt and verify status turns "active".
        async with sessions() as session:
            await session.execute(
                text(
                    "INSERT INTO webhook_events "
                    "(id, provider, provider_installation_id, gitlab_connection_id, "
                    "installation_external_id, delivery_id, event, payload) "
                    "VALUES (:id, 'gitlab', :inst, :inst, 1, :delivery, "
                    "'Merge Request Hook', '{}'::jsonb)"
                ),
                {
                    "id": str(uuid4()),
                    "inst": str(conn_a.installation_id),
                    "delivery": f"gitlab:{conn_a.installation_id}:{'0' * 64}",
                },
            )
            # Also seed an active run for A that must be cancelled on disconnect.
            rule_id = await session.scalar(
                text(
                    "SELECT id FROM rule_versions "
                    "WHERE repository_id = :repo AND is_active IS TRUE LIMIT 1"
                ),
                {"repo": str(conn_a.repository_id)},
            )
            prompt_id = await session.scalar(
                text(
                    "SELECT id FROM prompt_versions "
                    "WHERE key = 'review.system' AND is_active IS TRUE LIMIT 1"
                )
            )
            change_a = uuid4()
            await session.execute(
                text(
                    "INSERT INTO code_changes (id, repository_id, external_id, external_number, "
                    "title, source_branch, target_branch, base_sha, head_sha, state, web_url) "
                    "VALUES (:id, :repo, 1, 1, 'test mr', 'feat', 'main', :base, :head, 'open', "
                    "'https://gitlab.com/group/project-101/-/merge_requests/1')"
                ),
                {
                    "id": str(change_a),
                    "repo": str(conn_a.repository_id),
                    "base": "2" * 40,
                    "head": "1" * 40,
                },
            )
            run_a = uuid4()
            await session.execute(
                text(
                    "INSERT INTO runs (id, code_change_id, origin_provider_installation_id, "
                    "base_sha, head_sha, state, trigger, idempotency_key, engine, "
                    "rule_version_id, prompt_version_id, attempt, available_at) "
                    "VALUES (:id, :change, :inst, :base, :head, 'queued', 'manual', :key, 'fast', "
                    ":rule, :prompt, 0, clock_timestamp())"
                ),
                {
                    "id": str(run_a),
                    "change": str(change_a),
                    "inst": str(conn_a.installation_id),
                    "base": "2" * 40,
                    "head": "1" * 40,
                    "key": uuid4().hex * 2,
                    "rule": str(rule_id),
                    "prompt": str(prompt_id),
                },
            )
            await session.commit()

        listed_a_active = await service.list_connections(scope=scope_a, workspace_id=ws_a)
        assert listed_a_active[0].status == "active"

        # Disconnect A: revokes only A, cancels A's active run, leaves B untouched.
        await service.disconnect(
            scope=scope_a, workspace_id=ws_a, installation_id=conn_a.installation_id
        )
        assert await service.list_connections(scope=scope_a, workspace_id=ws_a) == ()
        listed_b = await service.list_connections(scope=scope_b, workspace_id=ws_b)
        assert [item.installation_id for item in listed_b] == [conn_b.installation_id]

        # Next webhook auth on revoked A is denied (invalid_credentials -> 401).
        reader = SqlAlchemyGitLabWebhookAuthReader(sessions)
        verifier = GitLabWebhookSecretVerifierAdapter()
        authenticator = AuthenticateGitLabWebhook(reader=reader, verifier=verifier)
        assert (
            await authenticator.execute(
                connection_id=conn_a.installation_id, secret=conn_a.webhook_secret
            )
            == GitLabWebhookAuthStatus.INVALID_CREDENTIALS
        )
        assert (
            await authenticator.execute(
                connection_id=conn_b.installation_id, secret=conn_b.webhook_secret
            )
            == GitLabWebhookAuthStatus.AUTHENTICATED
        )

        # Active run is cancelled with installation_revoked.
        async with sessions() as session:
            state, error_code = (
                await session.execute(
                    text("SELECT state, error_code FROM runs WHERE id = :id"),
                    {"id": str(run_a)},
                )
            ).one()
            assert (state, error_code) == ("cancelled", "installation_revoked")

        # Reconnecting the same project_id succeeds after disconnect.
        reconnected = await service.connect(
            scope=scope_a, workspace_id=ws_a, token=_TOKEN, project_id=101
        )
        assert reconnected.installation_id != conn_a.installation_id
        assert reconnected.status == "awaiting_webhook"
    finally:
        await async_engine.dispose()


@pytest.mark.anyio
async def test_gitlab_hook_id_persisted_and_cleared_in_postgres(
    portal_pg: tuple[str, str, UUID, UUID],
) -> None:
    database_url, schema, ws_a, _ = portal_pg
    async_engine = create_async_engine(
        database_url,
        hide_parameters=True,
        connect_args={"options": f"-csearch_path={schema}"},
    )
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)
    try:
        hooks = _StubHooks(hook_id=555, delete_ok=False)
        service = _make_service(sessions, hooks=hooks)
        scope_a = AuthScope(user_id=1, workspace_ids=(ws_a,))

        conn = await service.connect(scope=scope_a, workspace_id=ws_a, token=_TOKEN, project_id=303)
        assert conn.webhook_auto_created is True
        assert conn.webhook_secret is None
        async with sessions() as session:
            stored_hook_id = await session.scalar(
                text(
                    "SELECT webhook_hook_id FROM gitlab_connections "
                    "WHERE provider_installation_id = :id"
                ),
                {"id": str(conn.installation_id)},
            )
            assert stored_hook_id == 555

        result = await service.disconnect(
            scope=scope_a, workspace_id=ws_a, installation_id=conn.installation_id
        )
        assert result.webhook_removed is False
        assert result.manual_webhook_cleanup_required is True
        assert hooks.deleted == [(303, 555)]
        async with sessions() as session:
            cleared_hook_id, revoked_at = (
                await session.execute(
                    text(
                        "SELECT webhook_hook_id, revoked_at FROM gitlab_connections "
                        "WHERE provider_installation_id = :id"
                    ),
                    {"id": str(conn.installation_id)},
                )
            ).one()
            assert cleared_hook_id is None
            assert revoked_at is not None
    finally:
        await async_engine.dispose()


@pytest.mark.anyio
async def test_portal_connect_denies_non_member_without_reserving_project(
    portal_pg: tuple[str, str, UUID, UUID],
) -> None:
    database_url, schema, ws_a, ws_b = portal_pg
    async_engine = create_async_engine(
        database_url,
        hide_parameters=True,
        connect_args={"options": f"-csearch_path={schema}"},
    )
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)
    non_member_token = "synthetic-non-member-token-12345"
    member_token = "synthetic-member-token-67890"
    try:
        service = _make_service(
            sessions, projects=_StubProjects(denied_tokens=frozenset({non_member_token}))
        )
        scope_a = AuthScope(user_id=1, workspace_ids=(ws_a,))
        scope_b = AuthScope(user_id=2, workspace_ids=(ws_b,))

        with pytest.raises(GitLabManagementError) as exc:
            await service.connect(
                scope=scope_a, workspace_id=ws_a, token=non_member_token, project_id=404
            )
        assert exc.value.code == "project_access_denied"

        async with sessions() as session:
            for table in (
                "provider_installations",
                "gitlab_connections",
                "gitlab_project_bindings",
                "repositories",
            ):
                count = await session.scalar(text(f"SELECT count(*) FROM {table}"))
                assert count == 0, table

        connected = await service.connect(
            scope=scope_b, workspace_id=ws_b, token=member_token, project_id=404
        )
        assert connected.project_id == 404
        assert connected.status == "awaiting_webhook"
    finally:
        await async_engine.dispose()
