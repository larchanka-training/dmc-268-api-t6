"""Shared fakes and client helpers for GitLab portal connection tests (#375)."""

from __future__ import annotations

from collections.abc import Iterator
from uuid import UUID, uuid4

from fastapi.testclient import TestClient

from app.bootstrap.gitlab import get_gitlab_portal_connections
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
    GitLabProjectHookManager,
    GitLabWebhookHookTarget,
    ManageGitLabPortalConnections,
    PortalConnectionItem,
    PortalRepositorySummary,
)
from app.modules.repositories.application.installation_repositories import RepositorySnapshot
from app.modules.repositories.application.onboard_repository import (
    DefaultRuleSet,
    PersistedRuleVersion,
)
from app.modules.repositories.application.sync_installation_repositories import (
    RepositoryOnboardingInput,
)

WORKSPACE_A = UUID("11111111-1111-4111-8111-111111111111")
WORKSPACE_B = UUID("22222222-2222-4222-8222-000000000002")
TOKEN_CANARY = "synthetic-super-secret-canary-12345"
SECRET_CANARY = "whsec-one-time-secret-canary-abcdefghijklmnopqrstuvwxyz"


class FakeCodec:
    def __init__(self, *, fail_decrypt: bool = False) -> None:
        self.fail_decrypt = fail_decrypt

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
        if self.fail_decrypt:
            raise GitLabManagementError("credential_operation_failed")
        return credential.ciphertext.decode("ascii")

    def webhook_digest(self, secret: str) -> str:
        return "a" * 64


class FakeProjects:
    def __init__(
        self,
        *,
        fail_fetch: str | None = None,
        fail_auth: str | None = None,
        fail_membership: str | None = None,
    ) -> None:
        self.fail_fetch = fail_fetch
        self.fail_auth = fail_auth
        self.fail_membership = fail_membership
        self.calls: list[str] = []

    async def authenticate(self, *, origin: str, token: str) -> None:
        self.calls.append("authenticate")
        if self.fail_auth:
            raise GitLabManagementError(self.fail_auth)

    async def verify_project_membership(self, *, origin: str, token: str, project_id: int) -> None:
        self.calls.append(f"member:{project_id}")
        if self.fail_auth:
            raise GitLabManagementError(self.fail_auth)
        if self.fail_membership:
            raise GitLabManagementError(self.fail_membership)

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


class FakeStore:
    def __init__(self, *, fail_set_hook_id: bool = False) -> None:
        self.workspaces = {WORKSPACE_A, WORKSPACE_B}
        self.connections_by_id: dict[UUID, ConnectionSnapshot] = {}
        self.confirmed: set[UUID] = set()
        self.repos_by_id: dict[UUID, PortalRepositorySummary] = {}
        self.commits = 0
        self.revoked_ids: list[UUID] = []
        self.hook_ids: dict[UUID, int] = {}
        self.fail_set_hook_id = fail_set_hook_id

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
        if self.fail_set_hook_id:
            return False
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


class FakeUow:
    def __init__(self, store: FakeStore) -> None:
        self.connections = store

    async def __aenter__(self) -> FakeUow:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def commit(self) -> None:
        self.connections.commits += 1

    async def rollback(self) -> None:
        return None


def build_portal_service(
    store: FakeStore | None = None,
    projects: FakeProjects | None = None,
    *,
    codec: FakeCodec | None = None,
    hooks: GitLabProjectHookManager | None = None,
) -> tuple[ManageGitLabPortalConnections, FakeStore, FakeProjects]:
    actual_store = store or FakeStore()
    actual_projects = projects or FakeProjects()
    rules = {
        "backend": DefaultRuleSet(version=1, stack="backend", rules=[{"id": "b1", "text": "rule"}]),
        "frontend": DefaultRuleSet(
            version=1, stack="frontend", rules=[{"id": "f1", "text": "rule"}]
        ),
    }
    service = ManageGitLabPortalConnections(
        management_uow_factory=lambda: FakeUow(actual_store),
        portal_uow_factory=lambda: FakeUow(actual_store),
        codec=codec or FakeCodec(),
        projects=actual_projects,
        origin_policy=GitLabOriginPolicy(frozenset({DEFAULT_GITLAB_ORIGIN})),
        rule_sets=rules,
        webhook_base_url="https://api.example.test",
        secret_factory=lambda: SECRET_CANARY,
        hooks=hooks,
    )
    return service, actual_store, actual_projects


def client_for_portal(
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
