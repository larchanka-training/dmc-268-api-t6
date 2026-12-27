"""Workspace-scoped GitLab browser connection routes (#375)."""

from __future__ import annotations

from typing import Annotated, Literal, NoReturn
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException
from pydantic import ConfigDict, Field, field_validator

from app.bootstrap.gitlab import get_gitlab_portal_connections, get_gitlab_workspace_scope
from app.bootstrap.portal_auth import get_auth_scope
from app.modules.auth.application.scope import AuthScope
from app.modules.integrations.gitlab.application.manage_connection import GitLabManagementError
from app.modules.integrations.gitlab.application.portal_connections import (
    ConnectionStatus,
    ManageGitLabPortalConnections,
)
from app.modules.reviews.api.dtos import ApiDto

router = APIRouter(
    prefix="/api/workspaces/{workspace_id}/gitlab",
    tags=["gitlab"],
    dependencies=[Depends(get_auth_scope)],
)


class _GitLabTokenRequest(ApiDto):
    model_config = ConfigDict(extra="forbid")

    token: str = Field(
        min_length=1,
        max_length=4096,
        json_schema_extra={"pattern": r"^[!-~]+(?![\s\S])", "writeOnly": True},
    )

    @field_validator("token")
    @classmethod
    def validate_token(cls, value: str) -> str:
        if any(not 33 <= ord(char) <= 126 for char in value):
            raise ValueError("invalid GitLab token")
        return value


class GitLabDiscoveryRequest(_GitLabTokenRequest):
    page: int = Field(default=1, ge=1, le=10000)


class GitLabDiscoveredProject(ApiDto):
    id: int = Field(ge=1)
    path_with_namespace: str = Field(min_length=1)
    default_branch: str | None
    web_url: str = Field(min_length=1)
    is_private: bool
    archived: bool
    empty_repo: bool


class GitLabDiscoveryResponse(ApiDto):
    repositories: list[GitLabDiscoveredProject]
    next_page: int | None


class GitLabConnectRequest(_GitLabTokenRequest):
    project_id: int = Field(ge=1, le=9223372036854775807)


class GitLabWebhookSetup(ApiDto):
    url: str = Field(min_length=1)
    events: list[Literal["Merge Request Hook"]]
    secret: str | None = None
    auto_created: bool = False


class GitLabDisconnectResponse(ApiDto):
    webhook_removed: bool
    manual_webhook_cleanup_required: bool


class GitLabConnectResponse(ApiDto):
    id: UUID
    repository_id: UUID
    project_id: int = Field(ge=1)
    instance_origin: str = Field(min_length=1)
    status: ConnectionStatus
    intake_enabled: bool
    webhook: GitLabWebhookSetup


class GitLabConnectionRepositoryItem(ApiDto):
    id: UUID
    project_id: int = Field(ge=1)
    full_name: str = Field(min_length=1)
    web_url: str = Field(min_length=1)
    default_branch: str = Field(min_length=1)
    enabled: bool
    available: bool


class GitLabConnectionItem(ApiDto):
    id: UUID
    instance_origin: str = Field(min_length=1)
    status: ConnectionStatus
    intake_enabled: bool
    webhook_url: str = Field(min_length=1)
    repositories: list[GitLabConnectionRepositoryItem]


class GitLabConnectionList(ApiDto):
    connections: list[GitLabConnectionItem]


_STATUS_BY_CODE: dict[str, int] = {
    "workspace_not_found": 404,
    "connection_not_found": 404,
    "invalid_token": 400,
    "invalid_identity": 400,
    "invalid_origin": 400,
    "invalid_page": 400,
    "origin_not_allowed": 400,
    "private_origin_not_allowed": 400,
    "project_access_denied": 403,
    "project_unavailable": 422,
    "invalid_project": 422,
    "invalid_languages": 422,
    "project_identity_mismatch": 422,
    "project_reserved": 409,
    "installation_identity_conflict": 409,
    "connection_changed": 409,
    "connection_revoked": 409,
    "activation_no_bindings": 409,
    "activation_not_ready": 409,
    "provider_rate_limited": 429,
    "project_access_failed": 502,
    "prompt_not_seeded": 503,
    "rule_assets_missing": 503,
    "rule_assets_invalid": 503,
    "credential_operation_failed": 503,
    "activation_not_configured": 503,
}


def _raise_management(error: GitLabManagementError) -> NoReturn:
    status = _STATUS_BY_CODE.get(error.code, 409)
    raise HTTPException(status_code=status, detail=error.code) from None


@router.post("/discovery", response_model=GitLabDiscoveryResponse)
async def discover_gitlab_projects(
    workspace_id: UUID,
    body: GitLabDiscoveryRequest,
    scope: Annotated[AuthScope, Depends(get_gitlab_workspace_scope)],
    manager: Annotated[ManageGitLabPortalConnections, Depends(get_gitlab_portal_connections)],
) -> GitLabDiscoveryResponse:
    try:
        page = await manager.discover(
            scope=scope,
            workspace_id=workspace_id,
            token=body.token,
            page=body.page,
        )
    except GitLabManagementError as error:
        _raise_management(error)
    return GitLabDiscoveryResponse(
        repositories=[
            GitLabDiscoveredProject(
                id=project.id,
                path_with_namespace=project.path_with_namespace,
                default_branch=project.default_branch,
                web_url=project.web_url,
                is_private=project.is_private,
                archived=project.archived,
                empty_repo=project.empty_repo,
            )
            for project in page.projects
        ],
        next_page=page.next_page,
    )


@router.get("/connections", response_model=GitLabConnectionList)
async def list_gitlab_connections(
    workspace_id: UUID,
    scope: Annotated[AuthScope, Depends(get_gitlab_workspace_scope)],
    manager: Annotated[ManageGitLabPortalConnections, Depends(get_gitlab_portal_connections)],
) -> GitLabConnectionList:
    try:
        items = await manager.list_connections(scope=scope, workspace_id=workspace_id)
    except GitLabManagementError as error:
        _raise_management(error)
    return GitLabConnectionList(
        connections=[
            GitLabConnectionItem(
                id=item.installation_id,
                instance_origin=item.instance_origin,
                status=item.status,
                intake_enabled=item.intake_enabled,
                webhook_url=manager.webhook_url(item.installation_id),
                repositories=[
                    GitLabConnectionRepositoryItem(
                        id=repo.id,
                        project_id=repo.project_id,
                        full_name=repo.full_name,
                        web_url=repo.web_url,
                        default_branch=repo.default_branch,
                        enabled=repo.enabled,
                        available=repo.available,
                    )
                    for repo in item.repositories
                ],
            )
            for item in items
        ]
    )


@router.post("/connections", response_model=GitLabConnectResponse, status_code=201)
async def connect_gitlab_project(
    workspace_id: UUID,
    body: GitLabConnectRequest,
    scope: Annotated[AuthScope, Depends(get_gitlab_workspace_scope)],
    manager: Annotated[ManageGitLabPortalConnections, Depends(get_gitlab_portal_connections)],
) -> GitLabConnectResponse:
    try:
        result = await manager.connect(
            scope=scope,
            workspace_id=workspace_id,
            token=body.token,
            project_id=body.project_id,
        )
    except GitLabManagementError as error:
        _raise_management(error)
    return GitLabConnectResponse(
        id=result.installation_id,
        repository_id=result.repository_id,
        project_id=result.project_id,
        instance_origin=result.instance_origin,
        status=result.status,
        intake_enabled=result.intake_enabled,
        webhook=GitLabWebhookSetup(
            url=result.webhook_url,
            events=["Merge Request Hook"],
            secret=result.webhook_secret,
            auto_created=result.webhook_auto_created,
        ),
    )


@router.delete("/connections/{installation_id}", response_model=GitLabDisconnectResponse)
async def disconnect_gitlab_project(
    workspace_id: UUID,
    installation_id: UUID,
    scope: Annotated[AuthScope, Depends(get_gitlab_workspace_scope)],
    manager: Annotated[ManageGitLabPortalConnections, Depends(get_gitlab_portal_connections)],
) -> GitLabDisconnectResponse:
    try:
        result = await manager.disconnect(
            scope=scope,
            workspace_id=workspace_id,
            installation_id=installation_id,
        )
    except GitLabManagementError as error:
        _raise_management(error)
    return GitLabDisconnectResponse(
        webhook_removed=result.webhook_removed,
        manual_webhook_cleanup_required=result.manual_webhook_cleanup_required,
    )
