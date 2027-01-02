"""GitHub pull-request review gateway helpers (#171)."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest

from app.modules.reviews.application.publish_run_review import (
    PublishError,
    ReviewSubmission,
    SubmittedReview,
)
from app.modules.reviews.application.review_output import PublishedFinding
from app.modules.reviews.application.run_failures import RETRY_AFTER_CEILING
from app.modules.reviews.infrastructure.github_review_publication import (
    GitHubPullRequestReviewGateway,
    _posted_inline_finding_ids,
    _publish_error,
)
from tests.installation_onboarding_fakes import provider_checkpoint

_HEAD = "a" * 40
_HASH = "f" * 64
_ID_A = UUID("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa")
_ID_B = UUID("bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")


def _finding(
    *,
    finding_id: UUID,
    title: str,
    line: int = 40,
    start_line: int | None = None,
) -> PublishedFinding:
    return PublishedFinding(
        path="src/app.py",
        line=line,
        start_line=start_line,
        severity="high",
        category="correctness",
        title=title,
        body="Details.",
        suggestion=None,
        confidence=0.9,
        rule_name=None,
        finding_id=finding_id,
    )


def test_posted_inline_finding_ids_matches_comment_body_on_shared_line() -> None:
    """Two findings on one line: only the comment whose body matches counts as inline."""
    first = _finding(finding_id=_ID_A, title="Missing null check")
    second = _finding(finding_id=_ID_B, title="Unbounded loop")
    comments = [
        {
            "id": 901,
            "path": "src/app.py",
            "line": 40,
            "body": "**Unbounded loop**\n\nDetails.",
        }
    ]
    posted = _posted_inline_finding_ids(comments, (first, second))
    assert posted == frozenset({_ID_B})


def test_posted_inline_finding_ids_rejects_range_comment_for_single_line_finding() -> None:
    finding = _finding(finding_id=_ID_A, title="Narrow note", line=10, start_line=None)
    comments = [
        {
            "id": 902,
            "path": "src/app.py",
            "line": 10,
            "start_line": 8,
            "body": "**Narrow note**\n\nDetails.",
        }
    ]
    assert _posted_inline_finding_ids(comments, (finding,)) == frozenset()


def test_posted_inline_finding_ids_requires_the_same_path() -> None:
    finding = _finding(finding_id=_ID_A, title="Wrong file check")
    comments = [
        {"id": 903, "path": "src/other.py", "line": 40, "body": "**Wrong file check**\n\nDetails."}
    ]
    assert _posted_inline_finding_ids(comments, (finding,)) == frozenset()


def test_posted_inline_finding_ids_requires_the_same_line() -> None:
    finding = _finding(finding_id=_ID_A, title="Wrong line check", line=41)
    comments = [
        {"id": 904, "path": "src/app.py", "line": 40, "body": "**Wrong line check**\n\nDetails."}
    ]
    assert _posted_inline_finding_ids(comments, (finding,)) == frozenset()


def test_posted_inline_finding_ids_matches_a_ranged_comment_by_start_line() -> None:
    finding = _finding(finding_id=_ID_A, title="Range check", line=10, start_line=8)
    comments = [
        {
            "id": 905,
            "path": "src/app.py",
            "line": 10,
            "start_line": 8,
            "body": "**Range check**\n\nDetails.",
        }
    ]
    assert _posted_inline_finding_ids(comments, (finding,)) == frozenset({_ID_A})


def test_posted_inline_finding_ids_rejects_single_line_comment_for_ranged_finding() -> None:
    finding = _finding(finding_id=_ID_A, title="Range check", line=10, start_line=8)
    comments = [
        {"id": 906, "path": "src/app.py", "line": 10, "body": "**Range check**\n\nDetails."}
    ]
    assert _posted_inline_finding_ids(comments, (finding,)) == frozenset()


def test_posted_inline_finding_ids_uses_each_comment_at_most_once() -> None:
    """The same body on one line must not be credited to two findings (used check)."""
    first = _finding(finding_id=_ID_A, title="Duplicate text")
    second = _finding(finding_id=_ID_B, title="Duplicate text")
    comments = [
        {"id": 907, "path": "src/app.py", "line": 40, "body": "**Duplicate text**\n\nDetails."}
    ]
    assert _posted_inline_finding_ids(comments, (first, second)) == frozenset({_ID_A})


class _Tokens:
    async def get_installation_access_token(self, installation_external_id: int) -> str:
        return "token"


_SUGGESTION_BODY = "**Guard order**\n\nCheck is inverted.\n\n```suggestion\nx = 1\n```"
_RULE_LINK = (
    "https://github.com/octo/repo/blob/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    "/.review/rules.md?plain=1#L5-L8"
)


@pytest.mark.parametrize(
    ("rule_link", "expected_body"),
    [
        pytest.param(None, _SUGGESTION_BODY, id="no-link"),
        pytest.param(
            _RULE_LINK,
            f"{_SUGGESTION_BODY}\n\nRule: [.review/rules.md#L5-L8]({_RULE_LINK})",
            id="rule-link",
        ),
    ],
)
def test_redelivery_matches_inline_by_the_body_the_first_post_sent(
    rule_link: str | None, expected_body: str
) -> None:
    """POST → GET echo on the found-review path: what was sent is what is matched."""
    finding = PublishedFinding(
        path="src/app.py",
        line=3,
        start_line=2,
        severity="high",
        category="correctness",
        title="Guard order",
        body="Check is inverted.",
        suggestion="x = 1",
        confidence=0.9,
        rule_name=None,
        finding_id=_ID_A,
        rule_link=rule_link,
    )
    posted_comments: list[dict[str, Any]] = []
    marker = f"<!-- ai-review findings_hash={_HASH} -->"

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": _HEAD}})
        if request.method == "GET" and path.endswith("/pulls/7/reviews"):
            reviews = (
                [
                    {
                        "id": 55,
                        "commit_id": _HEAD,
                        "user": {"login": "reviewer[bot]", "type": "Bot"},
                        "body": f"summary body\n\n{marker}",
                    }
                ]
                if posted_comments
                else []
            )
            return httpx.Response(200, json=reviews)
        if request.method == "POST" and path.endswith("/reviews"):
            posted_comments.extend(json.loads(request.content)["comments"])
            return httpx.Response(200, json={"id": 55})
        if request.method == "GET" and path.endswith("/reviews/55/comments"):
            return httpx.Response(
                200,
                json=[{**item, "id": 700 + index} for index, item in enumerate(posted_comments)],
            )
        raise AssertionError(f"unexpected {request.method} {path}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    submission = ReviewSubmission(
        17, "octo/repo", 7, _HEAD, "COMMENT", "summary body", (finding,), _HASH
    )

    fresh = asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint))
    assert fresh == SubmittedReview(55, (700,), posted_inline_finding_ids=frozenset({_ID_A}))
    assert posted_comments == [
        {
            "path": "src/app.py",
            "line": 3,
            "side": "RIGHT",
            "start_line": 2,
            "body": expected_body,
        }
    ]

    found = asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint))
    assert found == SubmittedReview(55, (700,), posted_inline_finding_ids=frozenset({_ID_A}))


def test_fresh_post_treats_every_inline_finding_as_posted() -> None:
    """201 on the create is atomic: bodies and coordinates are not compared again."""
    finding = _finding(finding_id=_ID_A, title="Wrong branch", line=40, start_line=39)

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/pulls/7/reviews"):
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": _HEAD}})
        if request.method == "POST" and path.endswith("/reviews"):
            return httpx.Response(200, json={"id": 77})
        if request.method == "GET" and path.endswith("/reviews/77/comments"):
            # Drifted rendering (\r\n) and a wrong range: nothing byte-matches.
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 908,
                        "path": "src/app.py",
                        "line": 40,
                        "start_line": 39,
                        "body": "**Wrong branch**\r\n\r\nDetails.",
                    }
                ],
            )
        raise AssertionError(f"unexpected {request.method} {path}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    submission = ReviewSubmission(
        17, "octo/repo", 7, _HEAD, "COMMENT", "summary body", (finding,), _HASH
    )

    assert asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint)) == (
        SubmittedReview(77, (908,), posted_inline_finding_ids=frozenset({_ID_A}))
    )


def test_found_review_with_zero_comments_reports_empty_posted_inline_ids() -> None:
    finding = _finding(finding_id=_ID_A, title="Wrong branch", line=40)
    marker = f"<!-- ai-review findings_hash={_HASH} -->"

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/pulls/7/reviews"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 55,
                        "commit_id": _HEAD,
                        "user": {"login": "reviewer[bot]", "type": "Bot"},
                        "body": f"summary body\n\n{marker}",
                    }
                ],
            )
        if request.method == "GET" and path.endswith("/reviews/55/comments"):
            return httpx.Response(200, json=[])
        raise AssertionError(f"unexpected {request.method} {path}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    submission = ReviewSubmission(
        17, "octo/repo", 7, _HEAD, "COMMENT", "summary body", (finding,), _HASH
    )

    assert asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint)) == (
        SubmittedReview(55, (), posted_inline_finding_ids=frozenset())
    )


@pytest.mark.parametrize(
    ("retry_after", "date_header", "expected_delay"),
    [
        ("soon", None, None),
        ("1²", None, None),
        ("99999999999999", None, RETRY_AFTER_CEILING),
        ("9" * 5000, None, RETRY_AFTER_CEILING),
        ("Wed, 21 Oct 2015 07:30:00 GMT", "Wed, 21 Oct 2015 07:28:00 GMT", timedelta(seconds=120)),
        ("120", None, timedelta(seconds=120)),
    ],
)
def test_publish_error_uses_shared_retry_after_parser(
    retry_after: str, date_header: str | None, expected_delay: timedelta | None
) -> None:
    raw_headers: list[tuple[bytes, bytes]] = [(b"Retry-After", retry_after.encode("latin-1"))]
    if date_header is not None:
        raw_headers.append((b"Date", date_header.encode("ascii")))
    response = httpx.Response(
        429, headers=httpx.Headers(raw_headers), json={"message": "slow down"}
    )

    error = _publish_error(response, "")

    assert error.kind == "retryable"
    assert error.http_status == 429
    assert error.retry_after == expected_delay


def test_publish_error_403_ignores_non_numeric_retry_after_without_raising() -> None:
    response = httpx.Response(
        403,
        headers=httpx.Headers([(b"Retry-After", "1²".encode("latin-1"))]),
        json={"message": "Resource not accessible by integration"},
    )

    error = _publish_error(response, "")

    assert error.kind == "forbidden"
    assert error.http_status == 403
    assert error.retry_after is None


def test_submit_review_caps_oversized_retry_after_as_rate_limited_publish_error() -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/pulls/7/reviews"):
            return httpx.Response(
                403,
                headers={"Retry-After": "9" * 5000},
                json={"message": "API rate limit exceeded"},
            )
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    submission = ReviewSubmission(17, "octo/repo", 7, _HEAD, "COMMENT", "summary body", (), _HASH)

    with pytest.raises(PublishError) as exc_info:
        asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint))

    assert exc_info.value.kind == "retryable"
    assert exc_info.value.http_status == 403
    assert exc_info.value.retry_after == RETRY_AFTER_CEILING


def test_find_paginates_across_pages_and_matches_commit_and_bot_author() -> None:
    """_find follows Link: rel='next' and ignores stale commits or foreign authors (#731)."""
    marker = f"<!-- ai-review findings_hash={_HASH} -->"
    pages_requested: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/pulls/7/reviews"):
            page = request.url.params.get("page", "1")
            pages_requested.append(page)
            if page == "1":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 10,
                            "commit_id": "1" * 40,
                            "user": {"login": "reviewer[bot]", "type": "Bot"},
                            "body": marker,
                        },
                        {
                            "id": 11,
                            "commit_id": _HEAD,
                            "user": {"login": "stranger", "type": "User"},
                            "body": marker,
                        },
                    ],
                    headers={
                        "Link": (
                            "<https://api.github.test/repos/octo/repo/pulls/7/reviews?page=2>;"
                            ' rel="next"'
                        )
                    },
                )
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 12,
                        "commit_id": _HEAD,
                        "user": {"login": "reviewer[bot]", "type": "Bot"},
                        "body": f"summary\n\n{marker}",
                    }
                ],
            )
        if request.method == "GET" and path.endswith("/reviews/12/comments"):
            return httpx.Response(200, json=[])
        raise AssertionError(f"unexpected {request.method} {path}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    submission = ReviewSubmission(17, "octo/repo", 7, _HEAD, "COMMENT", "summary body", (), _HASH)

    result = asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint))

    assert result == SubmittedReview(12, (), posted_inline_finding_ids=None)
    assert pages_requested == ["1", "2"]


@pytest.mark.parametrize(
    ("review_user", "bot_login", "expect_reuse"),
    [
        ({"login": "other-app[bot]", "type": "Bot"}, "reviewer[bot]", False),
        ({"login": "Reviewer[BOT]", "type": "Bot"}, "reviewer[bot]", True),
        (None, None, False),
        ({"login": "", "type": "Bot"}, None, False),
        ({"login": "stranger", "type": "User"}, None, False),
    ],
)
def test_find_enforces_author_identity(
    review_user: dict[str, str] | None, bot_login: str | None, expect_reuse: bool
) -> None:
    """Explicit bot_login rejects other bots; missing or non-bot users never match (#731)."""
    marker = f"<!-- ai-review findings_hash={_HASH} -->"
    posts = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        path = request.url.path
        if request.method == "GET" and path.endswith("/pulls/7/reviews"):
            return httpx.Response(
                200,
                json=[{"id": 99, "commit_id": _HEAD, "user": review_user, "body": marker}],
            )
        if request.method == "GET" and path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": _HEAD}})
        if request.method == "POST" and path.endswith("/reviews"):
            posts += 1
            return httpx.Response(201, json={"id": 100})
        if request.method == "GET" and "/reviews/" in path and path.endswith("/comments"):
            return httpx.Response(200, json=[])
        raise AssertionError(f"unexpected {request.method} {path}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
        bot_login=bot_login,
    )
    submission = ReviewSubmission(17, "octo/repo", 7, _HEAD, "COMMENT", "summary body", (), _HASH)

    result = asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint))

    if expect_reuse:
        assert result.review_id == 99
        assert posts == 0
    else:
        assert result.review_id == 100
        assert posts == 1


def test_find_stops_with_retryable_error_when_reviews_exceed_page_limit() -> None:
    """Incomplete pagination (>50 pages) raises retryable PublishError with 0 POSTs (#731)."""
    gets = 0
    posts = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal gets, posts
        if request.method == "GET" and request.url.path.endswith("/pulls/7/reviews"):
            gets += 1
            next_page = gets + 1
            return httpx.Response(
                200,
                json=[{"id": gets, "commit_id": "1" * 40, "user": {"login": "other"}, "body": ""}],
                headers={
                    "Link": (
                        f"<https://api.github.test/repos/octo/repo/pulls/7/reviews?page={next_page}>"
                        '; rel="next"'
                    )
                },
            )
        if request.method == "POST":
            posts += 1
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    submission = ReviewSubmission(17, "octo/repo", 7, _HEAD, "COMMENT", "summary body", (), _HASH)

    with pytest.raises(PublishError) as exc_info:
        asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint))

    assert exc_info.value.kind == "retryable"
    assert gets == 50
    assert posts == 0


def test_worker_settings_passes_github_app_bot_login_to_review_gateway() -> None:
    """GITHUB_APP_BOT_LOGIN from worker env reaches review_gateway and rejects other bots (#731)."""
    from app.worker import WorkerSettings, review_gateway

    settings = WorkerSettings.from_environment(
        {
            "DATABASE_URL": "postgresql+psycopg://app:app@localhost:5432/app",
            "RABBITMQ_URL": "amqp://app:app@localhost:5672/",
            "GITHUB_APP_BOT_LOGIN": "dmc268-t6-reviewer[bot]",
        }
    )
    marker = f"<!-- ai-review findings_hash={_HASH} -->"
    posts = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        path = request.url.path
        if request.method == "GET" and path.endswith("/pulls/7/reviews"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 42,
                        "commit_id": _HEAD,
                        "user": {"login": "ai-codereviewer-bot[bot]", "type": "Bot"},
                        "body": marker,
                    }
                ],
            )
        if request.method == "GET" and path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": _HEAD}})
        if request.method == "POST" and path.endswith("/reviews"):
            posts += 1
            return httpx.Response(201, json={"id": 43})
        if request.method == "GET" and path.endswith("/reviews/43/comments"):
            return httpx.Response(200, json=[])
        raise AssertionError(f"unexpected {request.method} {path}")

    gateway = review_gateway(
        settings,
        httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        _Tokens(),
    )
    submission = ReviewSubmission(17, "octo/repo", 7, _HEAD, "COMMENT", "summary body", (), _HASH)

    result = asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint))

    assert result.review_id == 43
    assert posts == 1


@pytest.mark.parametrize(
    ("exc_factory", "expected_unknown"),
    [
        (lambda req: httpx.ReadTimeout("timeout", request=req), True),
        (lambda req: httpx.WriteTimeout("write timeout", request=req), True),
        (lambda req: httpx.RemoteProtocolError("drop", request=req), True),
        (lambda req: httpx.ConnectError("refused", request=req), False),
        (lambda req: httpx.ConnectTimeout("connect timeout", request=req), False),
        (lambda req: httpx.PoolTimeout("pool timeout", request=req), False),
    ],
    ids=[
        "read-timeout",
        "write-timeout",
        "protocol-error",
        "connect-error",
        "connect-timeout",
        "pool-timeout",
    ],
)
def test_post_transport_error_distinguishes_ambiguous_from_pre_send(
    exc_factory: Any, expected_unknown: bool
) -> None:
    """Only post-send transport failures mark outcome_unknown=True (#732)."""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/pulls/7/reviews"):
            return httpx.Response(200, json=[])
        if request.method == "GET" and request.url.path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": _HEAD}})
        if request.method == "POST" and request.url.path.endswith("/reviews"):
            raise exc_factory(request)
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    submission = ReviewSubmission(17, "octo/repo", 7, _HEAD, "COMMENT", "summary body", (), _HASH)

    with pytest.raises(PublishError) as exc_info:
        asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint))

    assert exc_info.value.kind == "retryable"
    assert exc_info.value.outcome_unknown is expected_unknown


def test_submit_review_with_allow_post_false_refuses_blind_retry() -> None:
    """When allow_post=False and recovery GET finds nothing, no second POST is sent (#732)."""
    posts = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.method == "GET" and request.url.path.endswith("/pulls/7/reviews"):
            return httpx.Response(200, json=[])
        if request.method == "POST":
            posts += 1
            return httpx.Response(201, json={"id": 1})
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    submission = ReviewSubmission(
        17, "octo/repo", 7, _HEAD, "COMMENT", "summary body", (), _HASH, allow_post=False
    )

    with pytest.raises(PublishError) as exc_info:
        asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint))

    assert exc_info.value.kind == "retryable"
    assert exc_info.value.outcome_unknown is True
    assert posts == 0


@pytest.mark.parametrize(
    ("status_code", "expected_unknown"),
    [(502, True), (422, False)],
    ids=["post-502", "post-422"],
)
def test_post_http_status_marks_only_5xx_as_outcome_unknown(
    status_code: int, expected_unknown: bool
) -> None:
    """5xx on POST is ambiguous (outcome_unknown=True); 4xx is an explicit rejection (#732)."""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/pulls/7/reviews"):
            return httpx.Response(200, json=[])
        if request.method == "GET" and request.url.path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": _HEAD}})
        if request.method == "POST" and request.url.path.endswith("/reviews"):
            return httpx.Response(status_code, json={"message": f"http {status_code}"})
        raise AssertionError(f"unexpected {request.method} {request.url.path}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    submission = ReviewSubmission(17, "octo/repo", 7, _HEAD, "COMMENT", "summary body", (), _HASH)

    with pytest.raises(PublishError) as exc_info:
        asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint))

    assert exc_info.value.outcome_unknown is expected_unknown


@pytest.mark.parametrize("comments_failure", ["timeout", "http_502", "http_403"])
def test_comment_lookup_failure_after_post_retains_review_receipt(comments_failure: str) -> None:
    """Once POST returned a review id, failing GET /comments returns posted receipt (#732)."""

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/pulls/7/reviews"):
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": _HEAD}})
        if request.method == "POST" and path.endswith("/reviews"):
            return httpx.Response(201, json={"id": 88})
        if request.method == "GET" and path.endswith("/reviews/88/comments"):
            if comments_failure == "timeout":
                raise httpx.ReadTimeout("comments timeout", request=request)
            status = 502 if comments_failure == "http_502" else 403
            return httpx.Response(status, json={"message": f"comments {status}"})
        raise AssertionError(f"unexpected {request.method} {path}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    submission = ReviewSubmission(17, "octo/repo", 7, _HEAD, "COMMENT", "summary body", (), _HASH)

    with pytest.raises(PublishError) as exc_info:
        asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint))

    assert exc_info.value.kind == "retryable"
    assert exc_info.value.posted == SubmittedReview(88, ())
