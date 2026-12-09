"""The pull request description badge, through the use case and its GitHub adapter (#455)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
import pytest

from app.modules.reviews.application.pr_description_badge import (
    InsertPrDescriptionBadge,
    PrDescriptionBadgeTarget,
    description_with_badge,
    pull_request_badge_url,
)
from app.modules.reviews.infrastructure.github_pr_body import GitHubPullRequestBody

RUN_ID = UUID("00000000-0000-4000-8000-000000000455")
NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
IMAGE = "https://api.test/api/badges/github/octo/repo/pulls/7.svg"
AUTHOR = "Fixes the parser.\n\nMore."
BLOCK = f"<!-- ai-review-badge -->\n![AI review]({IMAGE})\n<!-- /ai-review-badge -->"
TARGET = PrDescriptionBadgeTarget(installation_id=17, full_name="octo/repo", pr_number=7)


def test_pull_request_badge_url_points_at_this_pull_request() -> None:
    assert (
        pull_request_badge_url("https://api.test/", "octo/repo", 7)
        == "https://api.test/api/badges/github/octo/repo/pulls/7.svg"
    )


def test_the_block_is_inserted_at_the_start_and_the_rest_is_unchanged() -> None:
    assert description_with_badge(AUTHOR, IMAGE) == f"{BLOCK}\n{AUTHOR}"
    assert description_with_badge(None, IMAGE) == BLOCK


def test_a_second_pass_with_the_same_block_does_not_change_the_text() -> None:
    once = description_with_badge(AUTHOR, IMAGE)
    assert once is not None
    assert description_with_badge(once, IMAGE) is None
    assert description_with_badge(f"{BLOCK}\n", IMAGE) is None


@pytest.mark.parametrize(
    ("description", "expected"),
    [
        pytest.param(None, BLOCK, id="empty-description"),
        pytest.param("", BLOCK, id="empty-string"),
        pytest.param(
            f"{BLOCK.replace(chr(10), chr(13) + chr(10))}\r\nFixes the parser.\r\n",
            None,
            id="crlf-block-already-matches",
        ),
        pytest.param(
            "<!-- ai-review-badge -->\r\nstill the author's text",
            f"{BLOCK.replace(chr(10), chr(13) + chr(10))}\r\n"
            "<!-- ai-review-badge -->\r\nstill the author's text",
            id="unclosed-marker",
        ),
    ],
)
def test_newline_style_and_marker_edges(description: str | None, expected: str | None) -> None:
    assert description_with_badge(description, IMAGE) == expected


def test_repeated_blocks_collapse_to_one_at_the_start() -> None:
    old = (
        "<!-- ai-review-badge -->\n"
        "![AI review](https://api.test/api/badges/github/octo/repo.svg)\n"
        "<!-- /ai-review-badge -->"
    )
    other = (
        "<!-- ai-review-badge -->\n"
        "![AI review](https://api.test/old.svg)\n"
        "<!-- /ai-review-badge -->"
    )
    original = f"Intro\n{old}\nMiddle\n{other}\nTail"

    updated = description_with_badge(original, IMAGE)

    assert updated == f"{BLOCK}\nIntro\nMiddle\nTail"


def test_markers_around_author_text_are_not_removed() -> None:
    original = "<!-- ai-review-badge -->\nKeep this paragraph.\n<!-- /ai-review-badge -->"

    updated = description_with_badge(original, IMAGE)

    assert updated == f"{BLOCK}\n{original}"


class _Targets:
    def __init__(self, target: PrDescriptionBadgeTarget | None) -> None:
        self.target = target
        self.runs: list[UUID] = []

    async def for_run(self, run_id: UUID) -> PrDescriptionBadgeTarget | None:
        self.runs.append(run_id)
        return self.target


class _Trace:
    def __init__(self) -> None:
        self.records: list[tuple[str, dict[str, Any], Any]] = []

    async def record(
        self,
        run_id: UUID,
        tool: str,
        request: dict[str, Any],
        response: Any,
        started_at: datetime,
        duration_ms: int,
    ) -> None:
        assert run_id == RUN_ID
        assert started_at == NOW
        assert duration_ms >= 0
        self.records.append((tool, request, response))


class _Clock:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> datetime:
        self.calls += 1
        return NOW


def _insert(
    handler: Callable[[httpx.Request], httpx.Response],
    target: PrDescriptionBadgeTarget | None,
    *,
    api_public_url: str | None = "https://api.test",
    token_error: Exception | None = None,
) -> tuple[InsertPrDescriptionBadge, _Targets, _Trace, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return handler(request)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="https://api.github.test"
    )

    class Tokens:
        async def get_installation_access_token(self, installation_id: int) -> str:
            if token_error is not None:
                raise token_error
            assert installation_id == 17
            return "installation-token"

    targets, trace = _Targets(target), _Trace()
    use_case = InsertPrDescriptionBadge(
        targets=targets,
        github=GitHubPullRequestBody(client=client, token_provider=Tokens()),
        trace=trace,
        api_public_url=api_public_url,
        now=_Clock(),
    )
    return use_case, targets, trace, requests


def _json(status: int, payload: dict[str, Any]) -> httpx.Response:
    return httpx.Response(status, json=payload)


def test_a_disabled_or_unpublished_repository_does_not_call_github() -> None:
    use_case, targets, trace, requests = _insert(lambda _request: _json(500, {}), None)

    asyncio.run(use_case.execute(RUN_ID))

    assert targets.runs == [RUN_ID]
    assert requests == []
    assert trace.records == []


def test_without_a_public_api_url_github_is_not_called() -> None:
    use_case, _, trace, requests = _insert(
        lambda _request: _json(500, {}), TARGET, api_public_url=None
    )

    asyncio.run(use_case.execute(RUN_ID))

    assert requests == []
    assert trace.records == [
        (
            "github.pr_description_badge",
            {"pr_number": 7},
            {"skipped": "api_public_url_unset"},
        )
    ]


def test_the_description_is_replaced_once_and_a_repeat_does_not_write() -> None:
    bodies = {"current": AUTHOR}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _json(200, {"body": bodies["current"]})
        return _json(200, {})

    use_case, _, trace, requests = _insert(handler, TARGET)

    asyncio.run(use_case.execute(RUN_ID))
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/repos/octo/repo/pulls/7"
    assert requests[0].headers["authorization"] == "Bearer installation-token"
    assert requests[1].method == "PATCH"
    assert requests[1].url.path == "/repos/octo/repo/pulls/7"
    assert json.loads(requests[1].content) == {"body": f"{BLOCK}\n{AUTHOR}"}
    assert [item[0] for item in trace.records] == ["github.pr_description_badge"]
    assert trace.records[0][2] == {"replaced": True}

    bodies["current"] = f"{BLOCK}\n{AUTHOR}"
    before = len(requests)
    asyncio.run(use_case.execute(RUN_ID))
    assert [request.method for request in requests[before:]] == ["GET"]
    assert trace.records[-1][2] == {"unchanged": True}


@pytest.mark.parametrize("status", [403, 404, 422])
def test_a_github_refusal_is_traced_and_not_retried(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return _json(200, {"body": AUTHOR})
        return _json(status, {"message": "nope"})

    use_case, _, trace, requests = _insert(handler, TARGET)

    asyncio.run(use_case.execute(RUN_ID))

    assert [request.method for request in requests] == ["GET", "PATCH"]
    assert trace.records[0][2] == {"error": {"http_status": status, "message": "nope"}}


def test_a_refused_read_does_not_write() -> None:
    use_case, _, trace, requests = _insert(lambda _request: _json(403, {"message": "nope"}), TARGET)

    asyncio.run(use_case.execute(RUN_ID))

    assert [request.method for request in requests] == ["GET"]
    assert trace.records[0][2]["error"]["http_status"] == 403


def test_invalid_json_on_success_is_traced() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json")

    use_case, _, trace, requests = _insert(handler, TARGET)

    asyncio.run(use_case.execute(RUN_ID))

    assert [request.method for request in requests] == ["GET"]
    assert trace.records[0][2]["error"]["http_status"] is None
    assert "GitHub request failed" in trace.records[0][2]["error"]["message"]


def test_a_token_failure_is_traced_and_does_not_request_the_pull() -> None:
    use_case, _, trace, requests = _insert(
        lambda _request: _json(200, {"body": AUTHOR}),
        TARGET,
        token_error=ValueError("token payload is not an object"),
    )

    asyncio.run(use_case.execute(RUN_ID))

    assert requests == []
    assert trace.records[0][2]["error"]["http_status"] is None
    assert "token payload" in trace.records[0][2]["error"]["message"]


def test_a_transport_error_does_not_raise() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    use_case, _, trace, _requests = _insert(handler, TARGET)

    asyncio.run(use_case.execute(RUN_ID))

    assert trace.records[0][2]["error"]["http_status"] is None
    assert "down" in trace.records[0][2]["error"]["message"]
