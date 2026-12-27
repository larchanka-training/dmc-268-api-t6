"""Authenticated GitLab GETs for onboarding, outside database transactions.

Only /user, /projects/:id, /projects/:id/languages and /projects/:id/members/all/:user_id
are read. Read access does not establish permission to publish; operators need an API-scoped
token and an appropriate project role for later publication. Never probe by posting a discussion.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from decimal import Decimal
from typing import Any

import httpx

from app.modules.integrations.gitlab.application.manage_connection import (
    GitLabManagementError,
    GitLabOriginPolicy,
    validate_project_snapshot,
)
from app.modules.integrations.gitlab.application.portal_connections import (
    MIN_GITLAB_CONNECT_ACCESS_LEVEL,
    DiscoveredGitLabProject,
    DiscoveredGitLabProjectPage,
)
from app.modules.repositories.application.installation_repositories import RepositorySnapshot
from app.modules.repositories.application.sync_installation_repositories import (
    RepositoryOnboardingInput,
)


class GitLabProjectDetails:
    def __init__(self, client: httpx.AsyncClient, *, origin_policy: GitLabOriginPolicy) -> None:
        self._client = client
        self._origins = origin_policy

    async def authenticate(self, *, origin: str, token: str) -> None:
        await self._authenticate_user_id(origin=origin, token=token)

    async def _authenticate_user_id(self, *, origin: str, token: str) -> int:
        identity = await self._get(origin, token, "/user", "invalid_token")
        user_id = identity.get("id")
        if type(user_id) is not int or user_id <= 0 or identity.get("state") != "active":
            raise GitLabManagementError("invalid_token")
        return user_id

    async def verify_project_membership(self, *, origin: str, token: str, project_id: int) -> None:
        if type(project_id) is not int or not 0 < project_id <= 9223372036854775807:
            raise GitLabManagementError("invalid_identity")
        user_id = await self._authenticate_user_id(origin=origin, token=token)
        member = await self._get(
            origin,
            token,
            f"/projects/{project_id}/members/all/{user_id}",
            "project_access_failed",
            status_codes={
                401: "invalid_token",
                403: "project_access_denied",
                404: "project_access_denied",
                429: "provider_rate_limited",
            },
        )
        member_id = member.get("id")
        if member_id is not None and (type(member_id) is not int or member_id != user_id):
            raise GitLabManagementError("project_access_failed")
        access_level = member.get("access_level")
        if type(access_level) is not int:
            raise GitLabManagementError("project_access_failed")
        if access_level < MIN_GITLAB_CONNECT_ACCESS_LEVEL:
            raise GitLabManagementError("project_access_denied")

    async def fetch_project(
        self, *, origin: str, token: str, project_id: int
    ) -> RepositoryOnboardingInput:
        if type(project_id) is not int or not 0 < project_id <= 9223372036854775807:
            raise GitLabManagementError("invalid_identity")
        await self.authenticate(origin=origin, token=token)
        project = await self._get(origin, token, f"/projects/{project_id}", "invalid_project")
        if project.get("archived") is not False or project.get("empty_repo") is not False:
            raise GitLabManagementError("project_unavailable")
        project_id_value = project.get("id")
        path = project.get("path_with_namespace")
        branch = project.get("default_branch")
        web_url = project.get("web_url")
        if type(project_id_value) is not int or project_id_value != project_id:
            raise GitLabManagementError("project_identity_mismatch")
        if not isinstance(path, str) or not isinstance(branch, str) or not isinstance(web_url, str):
            raise GitLabManagementError("invalid_project")
        snapshot = RepositorySnapshot(project_id_value, path, branch, web_url)
        validate_project_snapshot(snapshot, origin=origin, project_id=project_id)
        languages = await self._get(
            origin, token, f"/projects/{project_id}/languages", "invalid_languages"
        )
        shares: dict[str, Decimal] = {}
        for name, value in languages.items():
            if not name or len(name) > 100 or type(value) not in (int, Decimal):
                raise GitLabManagementError("invalid_languages")
            share = Decimal(value)
            exponent = share.as_tuple().exponent
            if (
                not share.is_finite()
                or not isinstance(exponent, int)
                or not 0 <= share <= 100
                or exponent < -18
            ):
                raise GitLabManagementError("invalid_languages")
            if share > 0:
                shares[name] = share
        # Exact common decimal scale preserves ordering (including 49.9/50.1).
        # These are percentage weights, never fabricated Git tree byte sizes.
        places = max(
            (max(0, -int(share.as_tuple().exponent)) for share in shares.values()), default=0
        )
        scale = 10 ** max(2, places)
        weights = {name: int(share * scale) for name, share in shares.items()}
        return RepositoryOnboardingInput(snapshot, weights)

    async def list_projects(
        self, *, origin: str, token: str, page: int = 1, per_page: int = 100
    ) -> DiscoveredGitLabProjectPage:
        if type(page) is not int or not 1 <= page <= 10000:
            raise GitLabManagementError("invalid_page")
        if type(per_page) is not int or not 1 <= per_page <= 100:
            raise GitLabManagementError("invalid_page")
        await self.authenticate(origin=origin, token=token)
        raw_items, next_page = await self._get_list(
            origin,
            token,
            f"/projects?membership=true&archived=false&per_page={per_page}&page={page}",
            "invalid_project",
        )
        projects: list[DiscoveredGitLabProject] = []
        for item in raw_items:
            parsed = _parse_discovered_project(item)
            if parsed is not None:
                projects.append(parsed)
        return DiscoveredGitLabProjectPage(tuple(projects), next_page)

    async def _get(
        self,
        origin: str,
        token: str,
        path: str,
        invalid_code: str,
        *,
        status_codes: Mapping[int, str] | None = None,
    ) -> dict[str, Any]:
        body, _ = await self._request_json(
            origin,
            token,
            path,
            invalid_code,
            max_bytes=1048576,
            status_codes=status_codes,
        )
        if not isinstance(body, dict):
            raise GitLabManagementError(invalid_code)
        return body

    async def _get_list(
        self, origin: str, token: str, path: str, invalid_code: str
    ) -> tuple[list[Any], int | None]:
        body, headers = await self._request_json(
            origin, token, path, invalid_code, max_bytes=2097152
        )
        if not isinstance(body, list):
            raise GitLabManagementError(invalid_code)
        next_header = headers.get("x-next-page", "").strip()
        next_page: int | None = None
        if next_header.isdigit():
            candidate = int(next_header)
            if 1 <= candidate <= 10000:
                next_page = candidate
        return body, next_page

    async def _request_json(
        self,
        origin: str,
        token: str,
        path: str,
        invalid_code: str,
        *,
        max_bytes: int,
        status_codes: Mapping[int, str] | None = None,
    ) -> tuple[Any, httpx.Headers]:
        self._origins.validate(origin)
        if (
            not isinstance(token, str)
            or not 1 <= len(token) <= 4096
            or any(not 33 <= ord(c) <= 126 for c in token)
        ):
            raise GitLabManagementError("invalid_token")
        try:
            async with self._client.stream(
                "GET",
                f"{origin}/api/v4{path}",
                headers={"PRIVATE-TOKEN": token},
                follow_redirects=False,
            ) as response:
                if status_codes is not None:
                    mapped = status_codes.get(response.status_code)
                    if mapped is not None:
                        raise GitLabManagementError(mapped)
                    if response.status_code != 200:
                        raise GitLabManagementError("project_access_failed")
                else:
                    if response.status_code in (401, 403):
                        raise GitLabManagementError("invalid_token")
                    if response.status_code == 429:
                        raise GitLabManagementError("provider_rate_limited")
                    if response.status_code != 200:
                        raise GitLabManagementError("project_access_failed")
                headers = response.headers
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(body) + len(chunk) > max_bytes:
                        raise GitLabManagementError(invalid_code)
                    body.extend(chunk)
        except httpx.HTTPError:
            raise GitLabManagementError("project_access_failed") from None
        try:
            return json.loads(body, parse_float=Decimal), headers
        except (ValueError, UnicodeError):
            raise GitLabManagementError(invalid_code) from None


def _parse_discovered_project(item: Any) -> DiscoveredGitLabProject | None:
    if not isinstance(item, dict):
        return None
    project_id = item.get("id")
    path = item.get("path_with_namespace")
    web_url = item.get("web_url")
    default_branch = item.get("default_branch")
    visibility = item.get("visibility")
    if (
        type(project_id) is not int
        or not 0 < project_id <= 9223372036854775807
        or not isinstance(path, str)
        or not path
        or not isinstance(web_url, str)
        or not web_url
        or (default_branch is not None and not isinstance(default_branch, str))
    ):
        return None
    return DiscoveredGitLabProject(
        id=project_id,
        path_with_namespace=path,
        default_branch=default_branch,
        web_url=web_url,
        is_private=visibility != "public",
        archived=bool(item.get("archived", False)),
        empty_repo=bool(item.get("empty_repo", False)),
    )
