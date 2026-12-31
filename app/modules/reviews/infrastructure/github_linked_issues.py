"""GitHub App adapter for reading linked issues (#433 Part 1).

All requests go through the run's provider checkpoint and PIPELINE_SPEC §5.2 failure
classification. Missing/inaccessible repositories, PRs referenced as issues, 301/403/404/410/451
answers, and private-repository issues referenced from a public PR are skipped with a
log line instead of failing the review run.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, Field

from app.common.infrastructure.github_repository_path import repository_path_from_full_name
from app.modules.reviews.application.check_runs import RunProviderCheckpoint
from app.modules.reviews.application.linked_issues import (
    LinkedIssueRef,
    LinkedIssueSnapshotItem,
)
from app.modules.reviews.application.run_failures import RunFailure
from app.modules.reviews.application.vcs_diff import PullRequestLocator
from app.modules.reviews.infrastructure.github_vcs import (
    InstallationTokenProvider,
    _headers,
)
from app.modules.reviews.infrastructure.vcs_failures import (
    classify_vcs_error,
    github_rate_limit,
    plain_error_body,
)

_LOGGER = logging.getLogger(__name__)
_REQUEST_TIMEOUT = 10.0
_CLOSING_ISSUES_QUERY = (
    "query($owner: String!, $name: String!, $number: Int!) {"
    " repository(owner: $owner, name: $name) {"
    "  pullRequest(number: $number) {"
    "   closingIssuesReferences(first: 20) {"
    "    nodes { number repository { nameWithOwner } }"
    "   }"
    "  }"
    " }"
    "}"
)


class _RepoVisibility(BaseModel):
    model_config = ConfigDict(extra="ignore")

    private: bool


class _GraphQLRepoRef(BaseModel):
    model_config = ConfigDict(extra="ignore")

    nameWithOwner: str = Field(min_length=3)


class _GraphQLIssueNode(BaseModel):
    model_config = ConfigDict(extra="ignore")

    number: int = Field(gt=0)
    repository: _GraphQLRepoRef


class _GitHubIssue(BaseModel):
    model_config = ConfigDict(extra="ignore")

    number: int = Field(gt=0)
    title: str
    body: str | None = None
    html_url: str
    pull_request: dict[str, Any] | None = None


# No access, moved, deleted or blocked: the reference is skipped, the run goes on.
_SKIP_STATUSES = frozenset({301, 403, 404, 410, 451})


def _is_skip_status(exc: httpx.HTTPError) -> bool:
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    limited, _ = github_rate_limit(exc, body=plain_error_body(exc))
    if limited:
        return False
    return exc.response.status_code in _SKIP_STATUSES


def _check_graphql_errors(response: httpx.Response) -> object:
    """GitHub answers a rate limit and its own failure with HTTP 200 and ``errors``."""
    payload = response.json()
    errors = payload.get("errors") if isinstance(payload, dict) else None
    if not errors or (
        isinstance(errors, list)
        and all(isinstance(e, dict) and e.get("type") in {"FORBIDDEN", "NOT_FOUND"} for e in errors)
    ):
        return payload
    refused = httpx.HTTPStatusError("graphql", request=response.request, response=response)
    _, delay = github_rate_limit(refused, body=response.content)
    raise RunFailure("diff_fetch_failed", "GitHub GraphQL query failed", retry_after=delay)


def _http_status_label(exc: httpx.HTTPError) -> int | str:
    return exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else "error"


def _parse_closing_issue_nodes(
    payload: object, locator: PullRequestLocator
) -> tuple[LinkedIssueRef, ...]:
    if not isinstance(payload, dict) or payload.get("errors"):
        _LOGGER.warning(
            "Skipping closingIssuesReferences for %s#%s: GraphQL returned errors",
            locator.repository_full_name,
            locator.number,
        )
        return ()
    nodes: object = payload.get("data")
    for key in ("repository", "pullRequest", "closingIssuesReferences", "nodes"):
        nodes = nodes.get(key) if isinstance(nodes, dict) else None
    if not isinstance(nodes, list):
        return ()
    refs: list[LinkedIssueRef] = []
    for raw in nodes:
        if isinstance(raw, dict):
            node = _GraphQLIssueNode.model_validate(raw)
            refs.append(
                LinkedIssueRef(node.repository.nameWithOwner, node.number, "closing_reference")
            )
    return tuple(refs)


def _parse_linked_issue(raw: object, ref: LinkedIssueRef) -> LinkedIssueSnapshotItem | None:
    if not isinstance(raw, dict):
        _LOGGER.warning(
            "Skipping linked issue %s#%s: malformed response",
            ref.repository_full_name,
            ref.number,
        )
        return None
    if raw.get("pull_request") is not None:
        _LOGGER.info(
            "Skipping %s#%s: linked reference is a pull request, not an issue",
            ref.repository_full_name,
            ref.number,
        )
        return None
    issue = _GitHubIssue.model_validate(raw)
    return LinkedIssueSnapshotItem(
        repository_full_name=ref.repository_full_name,
        number=issue.number,
        title=issue.title,
        body=issue.body or "",
        truncated=False,
        url=issue.html_url,
        source=ref.source,
    )


class HttpGitHubLinkedIssuesProvider:
    """Fetch closing issue references and issue bodies using the PR's GitHub App token."""

    def __init__(
        self, *, client: httpx.AsyncClient, token_provider: InstallationTokenProvider
    ) -> None:
        self._client = client
        self._tokens = token_provider

    async def _token(self, installation_external_id: int) -> str:
        try:
            return await self._tokens.get_installation_access_token(installation_external_id)
        except httpx.HTTPError as exc:
            raise classify_vcs_error(exc, body=plain_error_body(exc)) from exc

    async def get_repository_private(
        self, locator: PullRequestLocator, *, checkpoint: RunProviderCheckpoint
    ) -> bool | None:
        return await self._fetch_repo_private(
            locator.installation_external_id,
            locator.repository_full_name,
            checkpoint=checkpoint,
        )

    async def get_closing_issue_refs(
        self, locator: PullRequestLocator, *, checkpoint: RunProviderCheckpoint
    ) -> tuple[LinkedIssueRef, ...]:
        owner, name = locator.repository_full_name.split("/", 1)
        await checkpoint()
        token = await self._token(locator.installation_external_id)
        await checkpoint()
        try:
            response = await self._client.post(
                "/graphql",
                headers=_headers(token),
                json={
                    "query": _CLOSING_ISSUES_QUERY,
                    "variables": {"owner": owner, "name": name, "number": locator.number},
                },
                timeout=_REQUEST_TIMEOUT,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            if _is_skip_status(exc):
                _LOGGER.warning(
                    "Skipping closingIssuesReferences for %s#%s: HTTP %s",
                    locator.repository_full_name,
                    locator.number,
                    _http_status_label(exc),
                )
                return ()
            raise classify_vcs_error(exc, body=plain_error_body(exc)) from exc
        return _parse_closing_issue_nodes(_check_graphql_errors(response), locator)

    async def _is_cross_repo_visible(
        self,
        locator: PullRequestLocator,
        ref: LinkedIssueRef,
        *,
        pr_is_private: bool,
        checkpoint: RunProviderCheckpoint,
    ) -> bool:
        if ref.repository_full_name.casefold() == locator.repository_full_name.casefold():
            return True
        target_private = await self._fetch_repo_private(
            locator.installation_external_id,
            ref.repository_full_name,
            checkpoint=checkpoint,
        )
        if target_private is None:
            return False
        if target_private and not pr_is_private:
            _LOGGER.warning(
                "Skipping private linked issue %s#%s for public PR %s#%s",
                ref.repository_full_name,
                ref.number,
                locator.repository_full_name,
                locator.number,
            )
            return False
        return True

    async def get_linked_issue(
        self,
        locator: PullRequestLocator,
        ref: LinkedIssueRef,
        *,
        pr_is_private: bool,
        checkpoint: RunProviderCheckpoint,
    ) -> LinkedIssueSnapshotItem | None:
        try:
            prefix = repository_path_from_full_name(ref.repository_full_name)
        except ValueError:
            _LOGGER.warning("Skipping invalid linked issue repository %s", ref.repository_full_name)
            return None
        visible = await self._is_cross_repo_visible(
            locator, ref, pr_is_private=pr_is_private, checkpoint=checkpoint
        )
        if not visible:
            return None
        await checkpoint()
        token = await self._token(locator.installation_external_id)
        await checkpoint()
        try:
            response = await self._client.get(
                f"{prefix}/issues/{ref.number}",
                headers=_headers(token),
                timeout=_REQUEST_TIMEOUT,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            if _is_skip_status(exc):
                _LOGGER.info(
                    "Skipping linked issue %s#%s: HTTP %s",
                    ref.repository_full_name,
                    ref.number,
                    _http_status_label(exc),
                )
                return None
            raise classify_vcs_error(exc, body=plain_error_body(exc)) from exc
        return _parse_linked_issue(response.json(), ref)

    async def _fetch_repo_private(
        self,
        installation_external_id: int,
        repository_full_name: str,
        *,
        checkpoint: RunProviderCheckpoint,
    ) -> bool | None:
        prefix = repository_path_from_full_name(repository_full_name)
        await checkpoint()
        token = await self._token(installation_external_id)
        await checkpoint()
        try:
            response = await self._client.get(
                prefix,
                headers=_headers(token),
                timeout=_REQUEST_TIMEOUT,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            if _is_skip_status(exc):
                _LOGGER.info(
                    "Skipping inaccessible repository %s: HTTP %s",
                    repository_full_name,
                    _http_status_label(exc),
                )
                return None
            raise classify_vcs_error(exc, body=plain_error_body(exc)) from exc
        return _RepoVisibility.model_validate(response.json()).private
