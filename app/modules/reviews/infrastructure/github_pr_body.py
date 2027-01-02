"""Read and write one GitHub pull request description (#455)."""

from __future__ import annotations

from typing import Any

import httpx

from app.common.infrastructure.github_repository_path import repository_path_from_full_name
from app.modules.reviews.application.pr_description_badge import (
    PrDescriptionBadgeTarget,
    PullRequestBodyError,
)
from app.modules.reviews.infrastructure.github_vcs import InstallationTokenProvider

_REQUEST_TIMEOUT = 10.0
_API_VERSION = "2022-11-28"


def _headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": _API_VERSION,
    }


def _redact_token(text: str, token: str) -> str:
    return text.replace(token, "***") if token else text


def _message(response: httpx.Response, token: str = "") -> str:
    try:
        body = response.json()
    except ValueError:
        return _redact_token(response.text, token)[:500]
    if isinstance(body, dict):
        return _redact_token(str(body.get("message", "")), token)[:500]
    return ""


class GitHubPullRequestBody:
    """One request per call. The caller does not repeat a write after an error."""

    def __init__(
        self, *, client: httpx.AsyncClient, token_provider: InstallationTokenProvider
    ) -> None:
        self._client = client
        self._tokens = token_provider

    async def read_body(self, target: PrDescriptionBadgeTarget) -> str | None:
        try:
            response = await self._request("GET", target, None)
            payload: Any = response.json()
        except PullRequestBodyError:
            raise
        except httpx.TransportError as exc:
            raise PullRequestBodyError(None, f"GitHub request failed: {exc}") from exc
        except ValueError as exc:
            raise PullRequestBodyError(None, f"GitHub request failed: {exc}") from exc
        if not isinstance(payload, dict):
            raise PullRequestBodyError(response.status_code, "pull request body is not an object")
        body = payload.get("body")
        if body is None:
            return None
        if not isinstance(body, str):
            raise PullRequestBodyError(response.status_code, "pull request body is not text")
        return body

    async def write_body(self, target: PrDescriptionBadgeTarget, body: str) -> None:
        await self._request("PATCH", target, {"body": body})

    async def _request(
        self, method: str, target: PrDescriptionBadgeTarget, payload: dict[str, str] | None
    ) -> httpx.Response:
        try:
            token = await self._tokens.get_installation_access_token(target.installation_id)
            path = f"{repository_path_from_full_name(target.full_name)}/pulls/{target.pr_number}"
            response = await self._client.request(
                method, path, headers=_headers(token), json=payload, timeout=_REQUEST_TIMEOUT
            )
        except httpx.TransportError as exc:
            raise PullRequestBodyError(None, f"GitHub request failed: {exc}") from exc
        except ValueError as exc:
            raise PullRequestBodyError(None, f"GitHub request failed: {exc}") from exc
        except httpx.HTTPStatusError as exc:
            raise PullRequestBodyError(
                exc.response.status_code, "GitHub installation token is unavailable"
            ) from exc
        if response.status_code >= 400:
            raise PullRequestBodyError(response.status_code, _message(response, token))
        return response
