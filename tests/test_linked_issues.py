"""Unit tests for linked GitHub issue parsing, limits, filtering, and snapshot reuse (#433)."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from uuid import UUID

import httpx
import pytest

from app.modules.reviews.application.linked_issues import (
    TRUNCATION_MARKER,
    CollectLinkedIssues,
    LinkedIssueRef,
    LinkedIssueSnapshotItem,
    LinkedIssuesSettings,
    parse_issue_refs,
    truncate_issue_body,
)
from app.modules.reviews.application.run_failures import RunFailure
from app.modules.reviews.application.vcs_diff import PullRequestLocator
from app.modules.reviews.infrastructure.github_linked_issues import (
    HttpGitHubLinkedIssuesProvider,
)

RUN_ID = UUID(int=433)
LOCATOR = PullRequestLocator(17, "octo/app", 99)


class _Tokens:
    async def get_installation_access_token(self, installation_external_id: int) -> str:
        return "ghs_test_token"


@dataclass
class _MemoryStore:
    rows: dict[UUID, tuple[LinkedIssueSnapshotItem, ...]] = field(default_factory=dict)
    loads: int = 0
    saves: int = 0

    async def load_linked_issues(self, run_id: UUID) -> tuple[LinkedIssueSnapshotItem, ...] | None:
        self.loads += 1
        return self.rows.get(run_id)

    async def save_linked_issues(
        self, run_id: UUID, issues: tuple[LinkedIssueSnapshotItem, ...]
    ) -> tuple[LinkedIssueSnapshotItem, ...]:
        self.saves += 1
        self.rows.setdefault(run_id, issues)
        return self.rows[run_id]


def test_parse_issue_refs_handles_local_cross_repo_and_urls_without_prs() -> None:
    description = (
        "Refs #12, also #12 and octo/other#7.\n"
        "See https://github.com/org/lib/issues/42#issuecomment-999 and "
        "https://github.com/org/lib/pull/55 and "
        "https://example.com/org/lib/issues/66.\n"
        "Heading ## 88 and identifier foo#99 and path a/b/c#100 are ignored.\n"
        "Follow-up (#15)."
    )
    refs = parse_issue_refs(description, current_repo="octo/app")
    assert refs == (
        LinkedIssueRef("octo/app", 12, "description"),
        LinkedIssueRef("octo/other", 7, "description"),
        LinkedIssueRef("org/lib", 42, "description"),
        LinkedIssueRef("octo/app", 15, "description"),
    )


def test_truncate_issue_body_respects_utf8_byte_budget() -> None:
    text = "Привет мир! " * 1000
    truncated, was_truncated = truncate_issue_body(text, 8192)
    assert was_truncated is True
    assert truncated.endswith(TRUNCATION_MARKER)
    assert len(truncated.encode("utf-8")) <= 8192

    short, short_truncated = truncate_issue_body("ok", 8192)
    assert (short, short_truncated) == ("ok", False)


def test_collect_linked_issues_enforces_limits_filters_and_checkpoints(
    caplog: pytest.LogCaptureFixture,
) -> None:
    checkpoints = 0

    async def checkpoint() -> None:
        nonlocal checkpoints
        checkpoints += 1

    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/graphql":
            return httpx.Response(
                200,
                json={
                    "data": {
                        "repository": {
                            "pullRequest": {
                                "closingIssuesReferences": {
                                    "nodes": [
                                        {"number": 1, "repository": {"nameWithOwner": "octo/app"}}
                                    ]
                                }
                            }
                        }
                    }
                },
            )
        if request.url.path == "/repos/octo/app":
            return httpx.Response(200, json={"private": False})
        if request.url.path == "/repos/octo/secret":
            return httpx.Response(200, json={"private": True})
        if request.url.path == "/repos/octo/gone":
            return httpx.Response(404, json={"message": "Not Found"})
        if request.url.path == "/repos/octo/app/issues/1":
            return httpx.Response(
                200,
                json={
                    "number": 1,
                    "title": "First",
                    "body": "A" * 9000,
                    "html_url": "https://github.com/octo/app/issues/1",
                },
            )
        if request.url.path == "/repos/octo/app/issues/2":
            return httpx.Response(
                200,
                json={
                    "number": 2,
                    "title": "Actually a PR",
                    "body": "PR body",
                    "html_url": "https://github.com/octo/app/pull/2",
                    "pull_request": {"url": "https://api.github.com/repos/octo/app/pulls/2"},
                },
            )
        if request.url.path == "/repos/octo/app/issues/3":
            return httpx.Response(404, json={"message": "Not Found"})
        if request.url.path == "/repos/octo/app/issues/4":
            return httpx.Response(
                200,
                json={
                    "number": 4,
                    "title": "Second",
                    "body": "ok",
                    "html_url": "https://github.com/octo/app/issues/4",
                },
            )
        if request.url.path == "/repos/octo/app/issues/5":
            return httpx.Response(
                200,
                json={
                    "number": 5,
                    "title": "Third",
                    "body": "ok",
                    "html_url": "https://github.com/octo/app/issues/5",
                },
            )
        if request.url.path == "/repos/octo/app/issues/6":
            return httpx.Response(
                200,
                json={
                    "number": 6,
                    "title": "Fourth (over cap)",
                    "body": "must not be fetched",
                    "html_url": "https://github.com/octo/app/issues/6",
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url.path}")

    async def scenario() -> tuple[tuple[LinkedIssueSnapshotItem, ...], ...]:
        async with httpx.AsyncClient(
            base_url="https://api.github.com", transport=httpx.MockTransport(handler)
        ) as client:
            provider = HttpGitHubLinkedIssuesProvider(client=client, token_provider=_Tokens())
            store = _MemoryStore()
            use_case = CollectLinkedIssues(
                provider=provider,
                store=store,
                settings=LinkedIssuesSettings(max_count=3, max_body_bytes=8192),
            )
            description = "Refs #1 #2 #3 octo/secret#10 octo/gone#11 #4 #5 #6"
            first = await use_case.execute(RUN_ID, LOCATOR, description, checkpoint=checkpoint)
            count_after_first = len(calls)
            # Second call (retry) reads snapshot only: zero extra GitHub calls.
            second = await use_case.execute(RUN_ID, LOCATOR, "Refs #6", checkpoint=checkpoint)
            assert len(calls) == count_after_first
            return first, second

    with caplog.at_level(logging.INFO):
        first, second = asyncio.run(scenario())

    assert first == second
    assert [(item.repository_full_name, item.number, item.source) for item in first] == [
        ("octo/app", 1, "closing_reference"),
        ("octo/app", 4, "description"),
        ("octo/app", 5, "description"),
    ]
    assert first[0].truncated is True
    assert first[0].body.endswith(TRUNCATION_MARKER)
    assert len(first[0].body.encode("utf-8")) <= 8192
    assert not any(path.endswith("/issues/6") for _, path in calls)
    assert checkpoints >= len(calls) * 2
    assert "pull request" in caplog.text
    assert "private linked issue" in caplog.text
    assert "octo/gone" in caplog.text


def test_collect_linked_issues_propagates_rate_limit_via_vcs_failure_classification() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/graphql":
            return httpx.Response(
                429,
                headers={"Retry-After": "120"},
                content=json.dumps({"message": "rate limit"}).encode(),
            )
        raise AssertionError(f"Unexpected request: {request.url.path}")

    async def checkpoint() -> None:
        return None

    async def scenario() -> None:
        async with httpx.AsyncClient(
            base_url="https://api.github.com", transport=httpx.MockTransport(handler)
        ) as client:
            provider = HttpGitHubLinkedIssuesProvider(client=client, token_provider=_Tokens())
            use_case = CollectLinkedIssues(provider=provider, store=_MemoryStore())
            with pytest.raises(RunFailure) as exc_info:
                await use_case.execute(RUN_ID, LOCATOR, "Refs #1", checkpoint=checkpoint)
            assert exc_info.value.error_code == "diff_fetch_failed"
            assert exc_info.value.retry_after is not None

    asyncio.run(scenario())


def test_collect_linked_issues_skips_non_github_provider() -> None:
    store = _MemoryStore()

    class _BoomProvider:
        async def get_repository_private(self, *args: object, **kwargs: object) -> bool | None:
            raise AssertionError("must not be called")

        async def get_closing_issue_refs(
            self, *args: object, **kwargs: object
        ) -> tuple[LinkedIssueRef, ...]:
            raise AssertionError("must not be called")

        async def get_linked_issue(
            self, *args: object, **kwargs: object
        ) -> LinkedIssueSnapshotItem | None:
            raise AssertionError("must not be called")

    async def checkpoint() -> None:
        return None

    gitlab = PullRequestLocator(
        17,
        "octo/app",
        5,
        provider="gitlab",
        origin_provider_installation_id=UUID(int=9),
        repository_external_id=101,
    )
    use_case = CollectLinkedIssues(provider=_BoomProvider(), store=store)
    assert asyncio.run(use_case.execute(RUN_ID, gitlab, "Refs #1", checkpoint=checkpoint)) == ()
    assert store.loads == 0
    assert store.saves == 0
