"""GitLab project webhook API client for self-service onboarding (#375 Part 2).

All requests execute strictly outside database transactions. Tokens, webhook
secrets, and response bodies are never included in exceptions or logs.
"""

from __future__ import annotations

import json
import logging

import httpx

from app.modules.integrations.gitlab.application.manage_connection import (
    GitLabManagementError,
    GitLabOriginPolicy,
)

_LOGGER = logging.getLogger(__name__)
_MAX_HOOK_RESPONSE_BYTES = 131072


class GitLabProjectHooks:
    def __init__(self, client: httpx.AsyncClient, *, origin_policy: GitLabOriginPolicy) -> None:
        self._client = client
        self._origins = origin_policy

    async def create_project_hook(
        self,
        *,
        origin: str,
        token: str,
        project_id: int,
        url: str,
        secret: str,
    ) -> int | None:
        """Attempt to create a Merge Request project hook.

        Returns the positive integer hook ID on success, or ``None`` on any
        permission, rate-limit (429), validation, HTTP, or payload error so the
        caller can fall back cleanly to manual webhook setup.
        """
        if not _valid_origin_token_project(self._origins, origin, token, project_id):
            return None
        payload = {
            "url": url,
            "token": secret,
            "merge_requests_events": True,
            "push_events": False,
            "enable_ssl_verification": True,
        }
        try:
            async with self._client.stream(
                "POST",
                f"{origin}/api/v4/projects/{project_id}/hooks",
                headers={"PRIVATE-TOKEN": token},
                json=payload,
                follow_redirects=False,
            ) as response:
                if response.status_code not in (200, 201):
                    _LOGGER.info(
                        "GitLab auto project hook skipped",
                        extra={"project_id": project_id, "status_code": response.status_code},
                    )
                    return None
                body = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=16384):
                    if len(body) + len(chunk) > _MAX_HOOK_RESPONSE_BYTES:
                        _LOGGER.warning(
                            "GitLab project hook response exceeded size limit",
                            extra={"project_id": project_id},
                        )
                        return None
                    body.extend(chunk)
        except httpx.HTTPError as error:
            _LOGGER.info(
                "GitLab auto project hook request failed",
                extra={"project_id": project_id, "error_type": type(error).__name__},
            )
            return None
        try:
            data = json.loads(body)
        except (ValueError, UnicodeError):
            return None
        if not isinstance(data, dict):
            return None
        hook_id = data.get("id")
        if type(hook_id) is not int or hook_id <= 0:
            return None
        return hook_id

    async def delete_project_hook(
        self,
        *,
        origin: str,
        token: str,
        project_id: int,
        hook_id: int,
    ) -> bool:
        """Delete a previously auto-created GitLab project hook.

        Returns ``True`` when the hook was deleted (200/204) or is already gone
        (404). Returns ``False`` on any error without blocking revocation.
        """
        if not _valid_origin_token_project(self._origins, origin, token, project_id):
            return False
        if type(hook_id) is not int or hook_id <= 0:
            return False
        try:
            response = await self._client.delete(
                f"{origin}/api/v4/projects/{project_id}/hooks/{hook_id}",
                headers={"PRIVATE-TOKEN": token},
                follow_redirects=False,
            )
        except httpx.HTTPError as error:
            _LOGGER.warning(
                "GitLab project hook delete failed",
                extra={
                    "project_id": project_id,
                    "hook_id": hook_id,
                    "error_type": type(error).__name__,
                },
            )
            return False
        if response.status_code in (200, 204, 404):
            return True
        _LOGGER.warning(
            "GitLab project hook delete returned non-success status",
            extra={
                "project_id": project_id,
                "hook_id": hook_id,
                "status_code": response.status_code,
            },
        )
        return False


def _valid_origin_token_project(
    origin_policy: GitLabOriginPolicy, origin: str, token: str, project_id: int
) -> bool:
    try:
        origin_policy.validate(origin)
    except GitLabManagementError:
        return False
    if (
        not isinstance(token, str)
        or not 1 <= len(token) <= 4096
        or any(not 33 <= ord(c) <= 126 for c in token)
    ):
        return False
    return type(project_id) is int and 0 < project_id <= 9223372036854775807
