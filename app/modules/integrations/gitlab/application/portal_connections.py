"""Portal-scoped GitLab connection management over trusted lifecycle use cases."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal, Protocol
from uuid import UUID, uuid4

from app.common.application.unit_of_work import UnitOfWork
from app.modules.auth.application.scope import AuthScope
from app.modules.integrations.gitlab.application.manage_connection import (
    CredentialEnvelope,
    GitLabConnectionLifecycle,
    GitLabCredentialCodec,
    GitLabManagementError,
    GitLabManagementUnitOfWork,
    GitLabOriginPolicy,
    GitLabProjectAccess,
    ManageGitLabConnection,
)
from app.modules.repositories.application.onboard_repository import DefaultRuleSet

DEFAULT_GITLAB_ORIGIN = "https://gitlab.com"
MIN_GITLAB_CONNECT_ACCESS_LEVEL = 20
GITLAB_WEBHOOK_EVENTS: tuple[str, ...] = ("Merge Request Hook",)
ConnectionStatus = Literal["awaiting_webhook", "active"]

_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class DiscoveredGitLabProject:
    id: int
    path_with_namespace: str
    default_branch: str | None
    web_url: str
    is_private: bool
    archived: bool
    empty_repo: bool


@dataclass(frozen=True)
class DiscoveredGitLabProjectPage:
    projects: tuple[DiscoveredGitLabProject, ...]
    next_page: int | None


@dataclass(frozen=True)
class PortalRepositorySummary:
    id: UUID
    project_id: int
    full_name: str
    web_url: str
    default_branch: str
    enabled: bool
    available: bool


@dataclass(frozen=True)
class PortalConnectionItem:
    installation_id: UUID
    instance_origin: str
    intake_enabled: bool
    status: ConnectionStatus
    repositories: tuple[PortalRepositorySummary, ...]


@dataclass(frozen=True)
class GitLabWebhookHookTarget:
    instance_origin: str
    project_id: int
    hook_id: int
    credential: CredentialEnvelope = field(repr=False)


@dataclass(frozen=True)
class PortalDisconnectResult:
    webhook_removed: bool
    manual_webhook_cleanup_required: bool


@dataclass(frozen=True)
class PortalConnectResult:
    installation_id: UUID
    repository_id: UUID
    project_id: int
    instance_origin: str
    intake_enabled: bool
    status: ConnectionStatus
    webhook_url: str
    webhook_secret: str | None = field(repr=False)
    webhook_auto_created: bool = False
    webhook_events: tuple[str, ...] = GITLAB_WEBHOOK_EVENTS


class GitLabProjectHookManager(Protocol):
    async def create_project_hook(
        self, *, origin: str, token: str, project_id: int, url: str, secret: str
    ) -> int | None: ...

    async def delete_project_hook(
        self, *, origin: str, token: str, project_id: int, hook_id: int
    ) -> bool: ...


class GitLabDiscoveryAccess(GitLabProjectAccess, Protocol):
    async def list_projects(
        self, *, origin: str, token: str, page: int = 1, per_page: int = 100
    ) -> DiscoveredGitLabProjectPage: ...

    async def verify_project_membership(
        self, *, origin: str, token: str, project_id: int
    ) -> None: ...


class GitLabPortalStore(Protocol):
    async def workspace_exists(self, workspace_id: UUID, *, lock: bool = False) -> bool: ...

    async def list_workspace_connections(
        self, workspace_id: UUID
    ) -> tuple[PortalConnectionItem, ...]: ...

    async def connection_workspace_id(
        self, installation_id: UUID, *, lock: bool = False
    ) -> UUID | None: ...

    async def set_webhook_hook_id(self, installation_id: UUID, hook_id: int) -> bool: ...

    async def webhook_hook_target(
        self, installation_id: UUID
    ) -> GitLabWebhookHookTarget | None: ...


class GitLabPortalUnitOfWork(UnitOfWork, Protocol):
    @property
    def connections(self) -> GitLabPortalStore: ...


class ManageGitLabPortalConnections:
    """Browser-facing GitLab self-service flows.

    All provider HTTP requests execute strictly outside database transactions via
    ``GitLabDiscoveryAccess``, ``ManageGitLabConnection``, and ``GitLabConnectionLifecycle``.
    """

    def __init__(
        self,
        *,
        management_uow_factory: Callable[[], GitLabManagementUnitOfWork],
        portal_uow_factory: Callable[[], GitLabPortalUnitOfWork],
        codec: GitLabCredentialCodec,
        projects: GitLabDiscoveryAccess,
        origin_policy: GitLabOriginPolicy,
        rule_sets: Mapping[str, DefaultRuleSet],
        webhook_base_url: str,
        secret_factory: Callable[[], str],
        hooks: GitLabProjectHookManager | None = None,
    ) -> None:
        self._portal_uow_factory = portal_uow_factory
        self._codec = codec
        self._projects = projects
        self._hooks = hooks
        self._origins = origin_policy
        self._webhook_base_url = webhook_base_url.rstrip("/")
        self._secret_factory = secret_factory
        self._manager = ManageGitLabConnection(
            uow_factory=management_uow_factory,
            codec=codec,
            projects=projects,
            origin_policy=origin_policy,
            rule_sets=rule_sets,
        )
        self._lifecycle = GitLabConnectionLifecycle(
            uow_factory=management_uow_factory,  # type: ignore[arg-type]
            codec=codec,
            projects=projects,
            origin_policy=origin_policy,
        )

    def webhook_url(self, installation_id: UUID) -> str:
        return f"{self._webhook_base_url}/webhooks/gitlab/{installation_id}"

    async def discover(
        self,
        *,
        scope: AuthScope,
        workspace_id: UUID,
        token: str,
        page: int = 1,
    ) -> DiscoveredGitLabProjectPage:
        _require_workspace_scope(scope, workspace_id)
        async with self._portal_uow_factory() as uow:
            if not await uow.connections.workspace_exists(workspace_id):
                raise GitLabManagementError("workspace_not_found")
        origin = self._origins.validate(DEFAULT_GITLAB_ORIGIN)
        return await self._projects.list_projects(origin=origin, token=token, page=page)

    async def list_connections(
        self, *, scope: AuthScope, workspace_id: UUID
    ) -> tuple[PortalConnectionItem, ...]:
        _require_workspace_scope(scope, workspace_id)
        async with self._portal_uow_factory() as uow:
            if not await uow.connections.workspace_exists(workspace_id):
                raise GitLabManagementError("workspace_not_found")
            return await uow.connections.list_workspace_connections(workspace_id)

    async def connect(
        self,
        *,
        scope: AuthScope,
        workspace_id: UUID,
        token: str,
        project_id: int,
    ) -> PortalConnectResult:
        _require_workspace_scope(scope, workspace_id)
        origin = self._origins.validate(DEFAULT_GITLAB_ORIGIN)
        await self._projects.verify_project_membership(
            origin=origin,
            token=token,
            project_id=project_id,
        )
        installation_id = uuid4()
        webhook_secret = self._secret_factory()
        await self._manager.create(
            installation_id=installation_id,
            workspace_id=workspace_id,
            instance_origin=origin,
            token=token,
            webhook_secret=webhook_secret,
        )
        try:
            binding = await self._manager.bind_project(
                installation_id=installation_id,
                project_id=project_id,
            )
            activated = await self._lifecycle.activate(
                installation_id=installation_id,
                expected_generation=1,
            )
        except Exception:
            await self._cleanup_partial_connection(installation_id)
            raise
        webhook_url = self.webhook_url(activated.installation_id)
        auto_created = await self._setup_project_hook(
            installation_id=activated.installation_id,
            origin=origin,
            token=token,
            project_id=project_id,
            webhook_url=webhook_url,
            webhook_secret=webhook_secret,
        )
        return PortalConnectResult(
            installation_id=activated.installation_id,
            repository_id=binding.repository_id,
            project_id=project_id,
            instance_origin=activated.instance_origin,
            intake_enabled=activated.intake_enabled,
            status="awaiting_webhook",
            webhook_url=webhook_url,
            webhook_secret=None if auto_created else webhook_secret,
            webhook_auto_created=auto_created,
        )

    async def _setup_project_hook(
        self,
        *,
        installation_id: UUID,
        origin: str,
        token: str,
        project_id: int,
        webhook_url: str,
        webhook_secret: str,
    ) -> bool:
        if self._hooks is None:
            return False
        hook_id = await self._hooks.create_project_hook(
            origin=origin,
            token=token,
            project_id=project_id,
            url=webhook_url,
            secret=webhook_secret,
        )
        if hook_id is None:
            return False
        try:
            stored = await self._record_hook_id(installation_id, hook_id)
        except Exception as error:
            _LOGGER.warning(
                "GitLab webhook hook ID persistence failed",
                extra={
                    "installation_id": str(installation_id),
                    "hook_id": hook_id,
                    "error_type": type(error).__name__,
                },
            )
            stored = False
        if stored:
            return True
        await self._compensate_project_hook(
            installation_id=installation_id,
            origin=origin,
            token=token,
            project_id=project_id,
            hook_id=hook_id,
        )
        return False

    async def _compensate_project_hook(
        self,
        *,
        installation_id: UUID,
        origin: str,
        token: str,
        project_id: int,
        hook_id: int,
    ) -> None:
        if self._hooks is None:
            return
        removed = await self._hooks.delete_project_hook(
            origin=origin,
            token=token,
            project_id=project_id,
            hook_id=hook_id,
        )
        if not removed:
            _LOGGER.warning(
                "GitLab compensating project hook delete failed",
                extra={
                    "installation_id": str(installation_id),
                    "project_id": project_id,
                    "hook_id": hook_id,
                },
            )

    async def disconnect(
        self,
        *,
        scope: AuthScope,
        workspace_id: UUID,
        installation_id: UUID,
    ) -> PortalDisconnectResult:
        _require_workspace_scope(scope, workspace_id)
        hook_target: GitLabWebhookHookTarget | None = None
        async with self._portal_uow_factory() as uow:
            if not await uow.connections.workspace_exists(workspace_id, lock=True):
                raise GitLabManagementError("workspace_not_found")
            owner_workspace_id = await uow.connections.connection_workspace_id(
                installation_id, lock=True
            )
            if owner_workspace_id == workspace_id and self._hooks is not None:
                hook_target = await uow.connections.webhook_hook_target(installation_id)
        if owner_workspace_id != workspace_id:
            raise GitLabManagementError("connection_not_found")
        webhook_removed = False
        manual_cleanup_required = False
        if hook_target is not None and self._hooks is not None:
            try:
                token = self._codec.decrypt(
                    hook_target.credential,
                    installation_id=installation_id,
                    workspace_id=workspace_id,
                    instance_origin=hook_target.instance_origin,
                )
            except GitLabManagementError:
                manual_cleanup_required = True
            else:
                webhook_removed = await self._hooks.delete_project_hook(
                    origin=hook_target.instance_origin,
                    token=token,
                    project_id=hook_target.project_id,
                    hook_id=hook_target.hook_id,
                )
                manual_cleanup_required = not webhook_removed
        await self._lifecycle.revoke_installation(installation_id=installation_id)
        return PortalDisconnectResult(
            webhook_removed=webhook_removed,
            manual_webhook_cleanup_required=manual_cleanup_required,
        )

    async def _record_hook_id(self, installation_id: UUID, hook_id: int) -> bool:
        async with self._portal_uow_factory() as uow:
            stored = await uow.connections.set_webhook_hook_id(installation_id, hook_id)
            if stored:
                await uow.commit()
            return stored

    async def _cleanup_partial_connection(self, installation_id: UUID) -> None:
        try:
            await self._lifecycle.revoke_installation(installation_id=installation_id)
        except Exception as error:
            _LOGGER.warning(
                "GitLab partial connection cleanup failed",
                extra={
                    "installation_id": str(installation_id),
                    "error_type": type(error).__name__,
                },
            )


def _require_workspace_scope(scope: AuthScope, workspace_id: UUID) -> None:
    if workspace_id not in scope.workspace_ids:
        raise GitLabManagementError("workspace_not_found")
