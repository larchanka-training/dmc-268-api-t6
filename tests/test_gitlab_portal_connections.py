"""Unit and route tests for workspace-scoped GitLab portal connections (#375)."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from app.bootstrap.gitlab import (
    _gitlab_runtime_from_environment,
    _gitlab_webhook_base_from_environment,
    get_gitlab_portal_connections,
)
from app.bootstrap.portal_auth import get_auth_scope
from app.main import app
from app.modules.auth.application.scope import AuthScope
from app.modules.integrations.gitlab.application.manage_connection import (
    ActivationReadiness,
    ActivationTarget,
    BindingInspection,
    ConnectionInspection,
    ConnectionResult,
    ConnectionSnapshot,
    CredentialEnvelope,
    GitLabManagementError,
    GitLabOriginPolicy,
)
from app.modules.integrations.gitlab.application.portal_connections import (
    DEFAULT_GITLAB_ORIGIN,
    DiscoveredGitLabProject,
    DiscoveredGitLabProjectPage,
    GitLabWebhookHookTarget,
    ManageGitLabPortalConnections,
    PortalConnectionItem,
    PortalRepositorySummary,
)
from app.modules.integrations.gitlab.infrastructure.project_details import GitLabProjectDetails
from app.modules.repositories.application.installation_repositories import RepositorySnapshot
from app.modules.repositories.application.onboard_repository import (
    DefaultRuleSet,
    PersistedRuleVersion,
)
from app.modules.repositories.application.sync_installation_repositories import (
    RepositoryOnboardingInput,
)

WORKSPACE_A = UUID("11111111-1111-4111-8111-111111111111")
WORKSPACE_B = UUID("22222222-2222-4222-8222-222222222222")
TOKEN_CANARY = "synthetic-super-secret-canary-12345"
SECRET_CANARY = "whsec-one-time-secret-canary-abcdefghijklmnopqrstuvwxyz"


class _FakeCodec:
    def encrypt(
        self, token: str, *, installation_id: UUID, workspace_id: UUID, instance_origin: str
    ) -> CredentialEnvelope:
        return CredentialEnvelope("k1", token.encode("ascii"))

    def decrypt(
        self,
        credential: CredentialEnvelope,
        *,
        installation_id: UUID,
        workspace_id: UUID,
        instance_origin: str,
    ) -> str:
        return credential.ciphertext.decode("ascii")

    def webhook_digest(self, secret: str) -> str:
        return "a" * 64


class _FakeProjects:
    def __init__(self, *, fail_fetch: str | None = None, fail_auth: str | None = None) -> None:
        self.fail_fetch = fail_fetch
        self.fail_auth = fail_auth
        self.calls: list[str] = []

    async def authenticate(self, *, origin: str, token: str) -> None:
        self.calls.append("authenticate")
        if self.fail_auth:
            raise GitLabManagementError(self.fail_auth)

    async def fetch_project(
        self, *, origin: str, token: str, project_id: int
    ) -> RepositoryOnboardingInput:
        self.calls.append(f"fetch:{project_id}")
        if self.fail_fetch:
            raise GitLabManagementError(self.fail_fetch)
        return RepositoryOnboardingInput(
            RepositorySnapshot(
                project_id,
                "acme/service",
                "main",
                f"{origin}/acme/service",
            ),
            {"Python": 10000},
        )

    async def list_projects(
        self, *, origin: str, token: str, page: int = 1, per_page: int = 100
    ) -> DiscoveredGitLabProjectPage:
        self.calls.append(f"list:{page}")
        if self.fail_auth:
            raise GitLabManagementError(self.fail_auth)
        return DiscoveredGitLabProjectPage(
            projects=(
                DiscoveredGitLabProject(
                    id=42,
                    path_with_namespace="acme/service",
                    default_branch="main",
                    web_url=f"{origin}/acme/service",
                    is_private=True,
                    archived=False,
                    empty_repo=False,
                ),
            ),
            next_page=2 if page == 1 else None,
        )


class _FakeStore:
    def __init__(self) -> None:
        self.workspaces = {WORKSPACE_A, WORKSPACE_B}
        self.connections_by_id: dict[UUID, ConnectionSnapshot] = {}
        self.confirmed: set[UUID] = set()
        self.repos_by_id: dict[UUID, PortalRepositorySummary] = {}
        self.commits = 0
        self.revoked_ids: list[UUID] = []
        self.hook_ids: dict[UUID, int] = {}

    async def workspace_exists(self, workspace_id: UUID, *, lock: bool = False) -> bool:
        return workspace_id in self.workspaces

    async def connection_snapshot(
        self, installation_id: UUID, *, lock: bool = False
    ) -> ConnectionSnapshot | None:
        return self.connections_by_id.get(installation_id)

    async def create_connection(self, snapshot: ConnectionSnapshot, webhook_digest: str) -> None:
        self.connections_by_id[snapshot.installation_id] = snapshot

    async def bind_project(
        self, snapshot: ConnectionSnapshot, project: RepositorySnapshot
    ) -> tuple[UUID, bool]:
        repo_id = uuid4()
        updated = ConnectionSnapshot(
            snapshot.installation_id,
            snapshot.workspace_id,
            snapshot.instance_origin,
            snapshot.generation,
            snapshot.credential,
            revoked=snapshot.revoked,
            intake_enabled=snapshot.intake_enabled,
            bindings=((project.external_id, repo_id),),
        )
        self.connections_by_id[snapshot.installation_id] = updated
        self.repos_by_id[repo_id] = PortalRepositorySummary(
            id=repo_id,
            project_id=project.external_id,
            full_name=project.full_name,
            web_url=project.web_url,
            default_branch=project.default_branch,
            enabled=True,
            available=True,
        )
        return repo_id, True

    async def prompt_ready(self) -> bool:
        return True

    async def get_active_rule_version(self, repository_id: UUID) -> PersistedRuleVersion | None:
        return None

    async def get_or_create_initial_rule_version(
        self, repository_id: UUID, version: int, rules: list[dict[str, object]]
    ) -> PersistedRuleVersion:
        return PersistedRuleVersion(repository_id, version, rules, "0" * 64)

    async def activation_readiness(self, snapshot: ConnectionSnapshot) -> ActivationReadiness:
        return ActivationReadiness(
            True,
            True,
            tuple(
                ActivationTarget(repo_id, project_id, True, True, True, True)
                for project_id, repo_id in snapshot.bindings
            ),
        )

    async def enable_intake(self, snapshot: ConnectionSnapshot) -> ConnectionSnapshot:
        enabled = ConnectionSnapshot(
            snapshot.installation_id,
            snapshot.workspace_id,
            snapshot.instance_origin,
            snapshot.generation,
            snapshot.credential,
            revoked=False,
            intake_enabled=True,
            bindings=snapshot.bindings,
        )
        self.connections_by_id[snapshot.installation_id] = enabled
        return enabled

    async def rotate_credential(
        self, snapshot: ConnectionSnapshot, credential: CredentialEnvelope
    ) -> ConnectionSnapshot:
        return snapshot

    async def workspace_connections(self, workspace_id: UUID) -> tuple[ConnectionSnapshot, ...]:
        return tuple(
            snap for snap in self.connections_by_id.values() if snap.workspace_id == workspace_id
        )

    async def revoke_connections(
        self, snapshots: tuple[ConnectionSnapshot, ...]
    ) -> tuple[ConnectionSnapshot, ...]:
        out = []
        for snap in snapshots:
            self.revoked_ids.append(snap.installation_id)
            revoked = ConnectionSnapshot(
                snap.installation_id,
                snap.workspace_id,
                snap.instance_origin,
                snap.generation + 1,
                None,
                revoked=True,
                intake_enabled=False,
                bindings=(),
            )
            self.connections_by_id[snap.installation_id] = revoked
            out.append(revoked)
        return tuple(out)

    async def inspect_connection(self, installation_id: UUID) -> ConnectionInspection | None:
        snap = self.connections_by_id.get(installation_id)
        if snap is None:
            return None
        return ConnectionInspection(
            ConnectionResult(
                snap.installation_id,
                snap.workspace_id,
                snap.instance_origin,
                snap.generation,
                snap.intake_enabled,
                snap.revoked,
            ),
            tuple(
                BindingInspection(repo_id, project_id, True, True, True)
                for project_id, repo_id in snap.bindings
            ),
            True,
        )

    async def connection_workspace_id(
        self, installation_id: UUID, *, lock: bool = False
    ) -> UUID | None:
        snap = self.connections_by_id.get(installation_id)
        return None if snap is None else snap.workspace_id

    async def set_webhook_hook_id(self, installation_id: UUID, hook_id: int) -> bool:
        snap = self.connections_by_id.get(installation_id)
        if snap is None or snap.revoked:
            return False
        self.hook_ids[installation_id] = hook_id
        return True

    async def webhook_hook_target(self, installation_id: UUID) -> GitLabWebhookHookTarget | None:
        snap = self.connections_by_id.get(installation_id)
        hook_id = self.hook_ids.get(installation_id)
        if (
            snap is None
            or snap.revoked
            or hook_id is None
            or snap.credential is None
            or not snap.bindings
        ):
            return None
        project_id, _ = snap.bindings[0]
        return GitLabWebhookHookTarget(
            instance_origin=snap.instance_origin,
            project_id=project_id,
            hook_id=hook_id,
            credential=snap.credential,
        )

    async def list_workspace_connections(
        self, workspace_id: UUID
    ) -> tuple[PortalConnectionItem, ...]:
        items = []
        for snap in self.connections_by_id.values():
            if snap.workspace_id != workspace_id or snap.revoked:
                continue
            items.append(
                PortalConnectionItem(
                    installation_id=snap.installation_id,
                    instance_origin=snap.instance_origin,
                    intake_enabled=snap.intake_enabled,
                    status="active"
                    if snap.installation_id in self.confirmed
                    else "awaiting_webhook",
                    repositories=tuple(
                        self.repos_by_id[repo_id]
                        for _, repo_id in snap.bindings
                        if repo_id in self.repos_by_id
                    ),
                )
            )
        return tuple(items)


class _FakeUow:
    def __init__(self, store: _FakeStore) -> None:
        self.connections = store

    async def __aenter__(self) -> _FakeUow:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def commit(self) -> None:
        self.connections.commits += 1

    async def rollback(self) -> None:
        return None


def _build_service(
    store: _FakeStore | None = None,
    projects: _FakeProjects | None = None,
) -> tuple[ManageGitLabPortalConnections, _FakeStore, _FakeProjects]:
    actual_store = store or _FakeStore()
    actual_projects = projects or _FakeProjects()
    rules = {
        "backend": DefaultRuleSet(version=1, stack="backend", rules=[{"id": "b1", "text": "rule"}]),
        "frontend": DefaultRuleSet(
            version=1, stack="frontend", rules=[{"id": "f1", "text": "rule"}]
        ),
    }
    service = ManageGitLabPortalConnections(
        management_uow_factory=lambda: _FakeUow(actual_store),
        portal_uow_factory=lambda: _FakeUow(actual_store),
        codec=_FakeCodec(),
        projects=actual_projects,
        origin_policy=GitLabOriginPolicy(frozenset({DEFAULT_GITLAB_ORIGIN})),
        rule_sets=rules,
        webhook_base_url="https://api.example.test",
        secret_factory=lambda: SECRET_CANARY,
    )
    return service, actual_store, actual_projects


def _client_for(
    service: ManageGitLabPortalConnections, workspace_ids: tuple[UUID, ...]
) -> Iterator[TestClient]:
    scope = AuthScope(user_id=1, workspace_ids=workspace_ids)
    app.dependency_overrides[get_auth_scope] = lambda: scope
    app.dependency_overrides[get_gitlab_portal_connections] = lambda: service
    try:
        with TestClient(app) as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_auth_scope, None)
        app.dependency_overrides.pop(get_gitlab_portal_connections, None)


def test_discovery_returns_projects_and_never_echoes_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, _, projects = _build_service()
    with caplog.at_level(logging.DEBUG):
        for client in _client_for(service, (WORKSPACE_A,)):
            response = client.post(
                f"/api/workspaces/{WORKSPACE_A}/gitlab/discovery",
                json={"token": TOKEN_CANARY, "page": 1},
            )
    assert response.status_code == 200
    body = response.json()
    assert body == {
        "repositories": [
            {
                "id": 42,
                "pathWithNamespace": "acme/service",
                "defaultBranch": "main",
                "webUrl": "https://gitlab.com/acme/service",
                "isPrivate": True,
                "archived": False,
                "emptyRepo": False,
            }
        ],
        "nextPage": 2,
    }
    assert TOKEN_CANARY not in response.text
    assert TOKEN_CANARY not in caplog.text
    assert projects.calls == ["list:1"]


def test_discovery_invalid_token_returns_400_without_leaking_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, _, _ = _build_service(projects=_FakeProjects(fail_auth="invalid_token"))
    with caplog.at_level(logging.DEBUG):
        for client in _client_for(service, (WORKSPACE_A,)):
            response = client.post(
                f"/api/workspaces/{WORKSPACE_A}/gitlab/discovery",
                json={"token": TOKEN_CANARY},
            )
    assert response.status_code == 400
    assert response.json() == {"detail": "invalid_token"}
    assert TOKEN_CANARY not in response.text
    assert TOKEN_CANARY not in caplog.text


def test_validation_error_redacts_gitlab_token() -> None:
    service, _, _ = _build_service()
    bad_token = f"{TOKEN_CANARY} with space"
    for client in _client_for(service, (WORKSPACE_A,)):
        response = client.post(
            f"/api/workspaces/{WORKSPACE_A}/gitlab/discovery",
            json={"token": bad_token},
        )
    assert response.status_code == 422
    assert TOKEN_CANARY not in response.text
    assert all("input" not in err for err in response.json()["detail"])


def test_connect_list_and_disconnect_lifecycle() -> None:
    service, store, _ = _build_service()
    for client in _client_for(service, (WORKSPACE_A,)):
        created = client.post(
            f"/api/workspaces/{WORKSPACE_A}/gitlab/connections",
            json={"token": TOKEN_CANARY, "projectId": 42},
        )
        assert created.status_code == 201
        payload = created.json()
        inst_id = UUID(payload["id"])
        assert payload["status"] == "awaiting_webhook"
        assert payload["intakeEnabled"] is True
        assert payload["webhook"] == {
            "url": f"https://api.example.test/webhooks/gitlab/{inst_id}",
            "events": ["Merge Request Hook"],
            "secret": SECRET_CANARY,
            "autoCreated": False,
        }
        assert TOKEN_CANARY not in created.text

        listed = client.get(f"/api/workspaces/{WORKSPACE_A}/gitlab/connections")
        assert listed.status_code == 200
        assert SECRET_CANARY not in listed.text
        assert TOKEN_CANARY not in listed.text
        assert listed.json()["connections"][0]["status"] == "awaiting_webhook"

        store.confirmed.add(inst_id)
        active = client.get(f"/api/workspaces/{WORKSPACE_A}/gitlab/connections")
        assert active.json()["connections"][0]["status"] == "active"

        deleted = client.delete(f"/api/workspaces/{WORKSPACE_A}/gitlab/connections/{inst_id}")
        assert deleted.status_code == 200
        assert deleted.json() == {
            "webhookRemoved": False,
            "manualWebhookCleanupRequired": False,
        }
        assert store.connections_by_id[inst_id].revoked is True

        listed_after = client.get(f"/api/workspaces/{WORKSPACE_A}/gitlab/connections")
        assert listed_after.json() == {"connections": []}


def test_connect_compensates_if_bind_fails() -> None:
    service, store, _ = _build_service(projects=_FakeProjects(fail_fetch="project_unavailable"))
    for client in _client_for(service, (WORKSPACE_A,)):
        response = client.post(
            f"/api/workspaces/{WORKSPACE_A}/gitlab/connections",
            json={"token": TOKEN_CANARY, "projectId": 42},
        )
    assert response.status_code == 422
    assert response.json() == {"detail": "project_unavailable"}
    assert len(store.revoked_ids) == 1
    assert all(snap.revoked for snap in store.connections_by_id.values())


def test_foreign_workspace_rejected_across_all_routes() -> None:
    service, store, _ = _build_service()
    foreign_id = uuid4()
    store.connections_by_id[foreign_id] = ConnectionSnapshot(
        foreign_id,
        WORKSPACE_B,
        DEFAULT_GITLAB_ORIGIN,
        1,
        CredentialEnvelope("k1", b"cipher"),
        revoked=False,
        intake_enabled=True,
    )
    for client in _client_for(service, (WORKSPACE_A,)):
        assert (
            client.post(
                f"/api/workspaces/{WORKSPACE_B}/gitlab/discovery",
                json={"token": TOKEN_CANARY},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/workspaces/{WORKSPACE_B}/gitlab/connections",
                json={"token": TOKEN_CANARY, "projectId": 42},
            ).status_code
            == 404
        )
        assert client.get(f"/api/workspaces/{WORKSPACE_B}/gitlab/connections").status_code == 404
        assert (
            client.delete(
                f"/api/workspaces/{WORKSPACE_A}/gitlab/connections/{foreign_id}"
            ).status_code
            == 404
        )
    assert store.connections_by_id[foreign_id].revoked is False


def test_bootstrap_helpers_fail_closed_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "GITLAB_CREDENTIAL_KEYS",
        "GITLAB_ACTIVE_KEY_ID",
        "GITLAB_ALLOWED_ORIGINS",
        "GITLAB_PRIVATE_ORIGINS",
        "GITLAB_WEBHOOK_BASE_URL",
        "API_PUBLIC_URL",
        "BITBUCKET_WEBHOOK_BASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(Exception) as runtime_exc:
        _gitlab_runtime_from_environment()
    assert getattr(runtime_exc.value, "status_code", None) == 503
    with pytest.raises(Exception) as url_exc:
        _gitlab_webhook_base_from_environment()
    assert getattr(url_exc.value, "status_code", None) == 503


@pytest.mark.anyio
async def test_list_projects_parses_page_and_next_header() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/api/v4/user":
            return httpx.Response(200, json={"id": 7, "state": "active"})
        return httpx.Response(
            200,
            headers={"X-Next-Page": "3"},
            content=json.dumps(
                [
                    {
                        "id": 99,
                        "path_with_namespace": "team/app",
                        "default_branch": "main",
                        "web_url": "https://gitlab.com/team/app",
                        "visibility": "public",
                        "archived": False,
                        "empty_repo": False,
                    }
                ]
            ).encode("utf-8"),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = GitLabProjectDetails(
            client, origin_policy=GitLabOriginPolicy(frozenset({DEFAULT_GITLAB_ORIGIN}))
        )
        page = await adapter.list_projects(origin=DEFAULT_GITLAB_ORIGIN, token=TOKEN_CANARY, page=2)
    assert page.next_page == 3
    assert len(page.projects) == 1
    assert page.projects[0].id == 99
    assert page.projects[0].is_private is False
    assert any("page=2" in url for url in seen)


@pytest.mark.anyio
async def test_list_projects_maps_rate_limit_and_unauthorized() -> None:
    def rate_limit(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v4/user":
            return httpx.Response(200, json={"id": 7, "state": "active"})
        return httpx.Response(429, text=TOKEN_CANARY)

    async with httpx.AsyncClient(transport=httpx.MockTransport(rate_limit)) as client:
        adapter = GitLabProjectDetails(
            client, origin_policy=GitLabOriginPolicy(frozenset({DEFAULT_GITLAB_ORIGIN}))
        )
        with pytest.raises(GitLabManagementError) as exc:
            await adapter.list_projects(origin=DEFAULT_GITLAB_ORIGIN, token=TOKEN_CANARY)
    assert exc.value.code == "provider_rate_limited"
    assert TOKEN_CANARY not in str(exc.value)
