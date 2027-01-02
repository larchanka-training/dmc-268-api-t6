"""GitHub App adapters for the bot check-run and the pull request review (SD §8.3)."""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

import httpx

from app.common.infrastructure.github_link_header import has_next_relation
from app.common.infrastructure.github_repository_path import (
    commit_sha_segment,
    repository_path_from_full_name,
)
from app.modules.reviews.application.check_runs import (
    CheckRunTarget,
    CheckRunView,
    RunProviderCheckpoint,
)
from app.modules.reviews.application.policy_snapshot import RULES_DOCUMENT_PATH
from app.modules.reviews.application.publish_run_review import (
    PublishError,
    ReviewSubmission,
    SubmittedReview,
)
from app.modules.reviews.application.review_output import PublishedFinding, comment_body
from app.modules.reviews.application.run_failures import RunCancelled, parse_retry_after
from app.modules.reviews.infrastructure.github_vcs import InstallationTokenProvider

_LOGGER = logging.getLogger(__name__)

CHECK_RUN_NAME = "AI Review"
_REQUEST_TIMEOUT = 10.0
_API_VERSION = "2022-11-28"


def _headers(token: str) -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": _API_VERSION,
    }


def _comment_body(finding: PublishedFinding) -> str:
    """The text of an inline comment, the same when it is posted and when it is looked for."""
    text = comment_body(finding.title, finding.body, finding.suggestion)
    if finding.rule_link is None:
        return text
    lines = finding.rule_link.rpartition("#")[2]
    return f"{text}\n\nRule: [{RULES_DOCUMENT_PATH}#{lines}]({finding.rule_link})"


def _marker(findings_hash: str) -> str:
    """Hidden body marker that makes a repeated publication find the posted review (Р-5)."""
    return f"<!-- ai-review findings_hash={findings_hash} -->"


class GitHubCheckRunGateway:
    def __init__(
        self, *, client: httpx.AsyncClient, token_provider: InstallationTokenProvider
    ) -> None:
        self._client = client
        self._tokens = token_provider

    async def upsert(
        self, target: CheckRunTarget, view: CheckRunView, *, checkpoint: RunProviderCheckpoint
    ) -> None:
        prefix = repository_path_from_full_name(target.repository_full_name)
        commit_check_runs = f"{prefix}/commits/{commit_sha_segment(target.head_sha)}/check-runs"
        await checkpoint()
        headers = _headers(await self._tokens.get_installation_access_token(target.installation_id))
        payload: dict[str, Any] = {
            "status": view.status,
            "output": {"title": view.title, "summary": view.summary},
        }
        if view.conclusion is not None:
            payload["conclusion"] = view.conclusion
        if view.details_url is not None:
            payload["details_url"] = view.details_url
        existing = await self._find(commit_check_runs, headers, target, checkpoint)
        await checkpoint()
        if existing is None:
            payload |= {
                "name": CHECK_RUN_NAME,
                "head_sha": target.head_sha,
                "external_id": str(target.run_id),
            }
            response = await self._client.post(
                f"{prefix}/check-runs", json=payload, headers=headers, timeout=_REQUEST_TIMEOUT
            )
        else:
            response = await self._client.patch(
                f"{prefix}/check-runs/{existing}",
                json=payload,
                headers=headers,
                timeout=_REQUEST_TIMEOUT,
            )
        response.raise_for_status()

    async def _find(
        self,
        path: str,
        headers: dict[str, str],
        target: CheckRunTarget,
        checkpoint: RunProviderCheckpoint,
    ) -> int | None:
        await checkpoint()
        response = await self._client.get(
            path,
            params={"check_name": CHECK_RUN_NAME, "filter": "all", "per_page": 100},
            headers=headers,
            timeout=_REQUEST_TIMEOUT,
        )
        response.raise_for_status()
        for item in response.json().get("check_runs", []):
            if item.get("external_id") == str(target.run_id):
                return int(item["id"])
        return None


def _redact_token(text: str, token: str) -> str:
    return text.replace(token, "***") if token else text


def _bearer_token(headers: dict[str, str]) -> str:
    return headers.get("Authorization", "").removeprefix("Bearer ")


def _publish_error(response: httpx.Response, token: str = "") -> PublishError:
    status = response.status_code
    try:
        message = _redact_token(str(response.json().get("message", "")), token)
        errors = _redact_token(str(response.json().get("errors", "")), token)
    except ValueError:
        message, errors = _redact_token(response.text, token)[:500], ""
    detail = f"{message} {errors}".strip()
    delay = parse_retry_after(
        response.headers.get("Retry-After"), date=response.headers.get("Date")
    )
    rate_limited = response.headers.get("X-RateLimit-Remaining") == "0" or delay is not None
    if status == 422:
        lowered = detail.lower()
        if "commit_id" in lowered or "not part of the pull request" in lowered:
            return PublishError("stale_commit", detail, http_status=status)
        return PublishError("coordinates", detail, http_status=status)
    if status == 404 or (status == 403 and not rate_limited):
        return PublishError("forbidden", detail, http_status=status)
    return PublishError("retryable", detail, http_status=status, retry_after=delay)


_MAX_REVIEW_PAGES = 50


def _is_own_review_author(user: object, bot_login: str | None) -> bool:
    if not isinstance(user, dict):
        return False
    login = user.get("login")
    if not isinstance(login, str) or not login:
        return False
    if bot_login is not None:
        return login.casefold() == bot_login.casefold()
    return user.get("type") == "Bot" or login.casefold().endswith("[bot]")


def _matches_submission(
    item: dict[str, Any], *, marker: str, commit_sha: str, bot_login: str | None
) -> bool:
    return (
        item.get("commit_id") == commit_sha
        and _is_own_review_author(item.get("user"), bot_login)
        and marker in (item.get("body") or "")
    )


_PRE_SEND_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


class GitHubPullRequestReviewGateway:
    def __init__(
        self,
        *,
        client: httpx.AsyncClient,
        token_provider: InstallationTokenProvider,
        bot_login: str | None = None,
    ) -> None:
        self._client = client
        self._tokens = token_provider
        self._bot_login = bot_login

    async def submit_review(
        self, submission: ReviewSubmission, *, checkpoint: RunProviderCheckpoint
    ) -> SubmittedReview:
        repository_path = repository_path_from_full_name(submission.repository_full_name)
        prefix = f"{repository_path}/pulls/{submission.pr_number}"
        try:
            await checkpoint()
            headers = _headers(
                await self._tokens.get_installation_access_token(submission.installation_id)
            )
            review_id = await self._find(prefix, headers, submission, checkpoint)
            # A fresh POST is atomic: 201 means every inline comment of this
            # submission exists on the provider already, so bodies are not
            # compared after the create. Body/coordinate matching only restores
            # placement for a review found by marker (_find).
            if review_id is None:
                if not submission.allow_post:
                    raise PublishError(
                        "retryable",
                        "Previous POST outcome is unknown; refusing blind retry",
                        outcome_unknown=True,
                    )
                fresh = True
                await self._ensure_current_head(prefix, headers, submission.commit_sha, checkpoint)
                review_id = await self._post(prefix, headers, submission, checkpoint)
            else:
                fresh = False
            # Keep the successful receipt for append-only audit if retirement fences
            # the next request. Finalization independently fences findings/comments.
            try:
                return await self._with_comments(
                    prefix, headers, review_id, checkpoint, submission.findings, fresh=fresh
                )
            except RunCancelled as exc:
                _LOGGER.info(
                    "Review receipt retained without comment lookup: review_id=%s reason=%s",
                    review_id,
                    str(exc),
                )
                return SubmittedReview(review_id, ())
            except PublishError as exc:
                # The review is on GitHub already: only the read of its comments failed.
                exc.kind, exc.posted = "retryable", SubmittedReview(review_id, ())
                raise
            except httpx.TransportError as exc:
                raise PublishError(
                    "retryable",
                    f"GitHub request failed: {exc}",
                    posted=SubmittedReview(review_id, ()),
                ) from exc
        except httpx.TransportError as exc:
            raise PublishError("retryable", f"GitHub request failed: {exc}") from exc

    async def _ensure_current_head(
        self,
        prefix: str,
        headers: dict[str, str],
        commit_sha: str,
        checkpoint: RunProviderCheckpoint,
    ) -> None:
        """GitHub, not PostgreSQL, knows a push that the webhook worker has not projected yet."""
        await checkpoint()
        response = await self._client.get(prefix, headers=headers, timeout=_REQUEST_TIMEOUT)
        if response.is_error:
            raise _publish_error(response, _bearer_token(headers))
        head = response.json().get("head", {}).get("sha")
        if head != commit_sha:
            raise PublishError("stale_commit", f"pull request head moved to {head}")

    async def _post(
        self,
        prefix: str,
        headers: dict[str, str],
        submission: ReviewSubmission,
        checkpoint: RunProviderCheckpoint,
    ) -> int:
        await checkpoint()
        try:
            response = await self._client.post(
                f"{prefix}/reviews",
                json={
                    "commit_id": submission.commit_sha,
                    "event": submission.event,
                    "body": f"{submission.body}\n\n{_marker(submission.findings_hash)}",
                    "comments": [
                        {
                            "path": item.path,
                            "line": item.line,
                            "side": "RIGHT",
                            **({"start_line": item.start_line} if item.start_line else {}),
                            "body": _comment_body(item),
                        }
                        for item in submission.findings
                    ],
                },
                headers=headers,
                timeout=_REQUEST_TIMEOUT,
            )
        except httpx.TransportError as exc:
            ambiguous = not isinstance(exc, _PRE_SEND_ERRORS)
            raise PublishError(
                "retryable", f"GitHub request failed: {exc}", outcome_unknown=ambiguous
            ) from exc
        if response.is_error:
            error = _publish_error(response, _bearer_token(headers))
            error.outcome_unknown = response.status_code >= 500
            raise error
        return int(response.json()["id"])

    async def _find(
        self,
        prefix: str,
        headers: dict[str, str],
        submission: ReviewSubmission,
        checkpoint: RunProviderCheckpoint,
    ) -> int | None:
        marker = _marker(submission.findings_hash)
        for page in range(1, _MAX_REVIEW_PAGES + 1):
            await checkpoint()
            response = await self._client.get(
                f"{prefix}/reviews",
                params={"per_page": 100, "page": page},
                headers=headers,
                timeout=_REQUEST_TIMEOUT,
            )
            if response.is_error:
                raise _publish_error(response, _bearer_token(headers))
            items = response.json()
            for item in items:
                if _matches_submission(
                    item,
                    marker=marker,
                    commit_sha=submission.commit_sha,
                    bot_login=self._bot_login,
                ):
                    return int(item["id"])
            if not items or not has_next_relation(response.headers.get("Link")):
                return None
        raise PublishError("retryable", f"reviews list is longer than {_MAX_REVIEW_PAGES} pages")

    async def _with_comments(
        self,
        prefix: str,
        headers: dict[str, str],
        review_id: int,
        checkpoint: RunProviderCheckpoint,
        findings: tuple[PublishedFinding, ...],
        *,
        fresh: bool,
    ) -> SubmittedReview:
        await checkpoint()
        response = await self._client.get(
            f"{prefix}/reviews/{review_id}/comments",
            params={"per_page": 100},
            headers=headers,
            timeout=_REQUEST_TIMEOUT,
        )
        if response.is_error:
            raise _publish_error(response, _bearer_token(headers))
        payload = response.json()
        comment_ids = tuple(int(item["id"]) for item in payload)
        posted: frozenset[UUID] | None = None
        if findings:
            if fresh:
                # Review creation is atomic: 201 means every inline comment of
                # this submission exists, whatever its exact rendered body.
                posted = frozenset(item.finding_id for item in findings)
            else:
                posted = _posted_inline_finding_ids(payload, findings)
        return SubmittedReview(review_id, comment_ids, posted_inline_finding_ids=posted)


def _posted_inline_finding_ids(
    comments: list[dict[str, Any]], findings: tuple[PublishedFinding, ...]
) -> frozenset[UUID]:
    posted: set[UUID] = set()
    used: set[int] = set()
    for finding in findings:
        expected_body = _comment_body(finding)
        for item in comments:
            comment_id = item.get("id")
            if not isinstance(comment_id, int) or comment_id in used:
                continue
            if item.get("body") != expected_body:
                continue
            if item.get("path") != finding.path or item.get("line") != finding.line:
                continue
            start = item.get("start_line")
            if finding.start_line is not None:
                if start != finding.start_line:
                    continue
            elif start is not None:
                continue
            posted.add(finding.finding_id)
            used.add(comment_id)
            break
    return frozenset(posted)
