"""The review.publish consumer: T14-T16 and GitHub publication retries (#34)."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest

from app.modules.reviews.application.check_runs import (
    CheckRunTarget,
    CheckRunView,
)
from app.modules.reviews.application.publish_run_review import (
    PublishError,
    PublishRunReview,
    ReviewSubmission,
    SubmittedReview,
)
from app.modules.reviews.application.queue_messages import ReviewPublishPointer
from app.modules.reviews.application.review_output import PublishedFinding
from app.modules.reviews.infrastructure.github_review_publication import (
    GitHubCheckRunGateway,
    GitHubPullRequestReviewGateway,
)
from tests.installation_onboarding_fakes import provider_checkpoint
from tests.publish_run_review_fakes import (
    FINDING as FINDING,
)
from tests.publish_run_review_fakes import (
    FINDING_ID as FINDING_ID,
)
from tests.publish_run_review_fakes import (
    HASH as HASH,
)
from tests.publish_run_review_fakes import (
    HEAD as HEAD,
)
from tests.publish_run_review_fakes import (
    NOW as NOW,
)
from tests.publish_run_review_fakes import (
    OTHER_FINDING_ID as OTHER_FINDING_ID,
)
from tests.publish_run_review_fakes import (
    POINTER as POINTER,
)
from tests.publish_run_review_fakes import (
    PROJECT_ID as PROJECT_ID,
)
from tests.publish_run_review_fakes import (
    RUN as RUN,
)
from tests.publish_run_review_fakes import (
    STORED_BODY as STORED_BODY,
)
from tests.publish_run_review_fakes import (
    CheckRuns as CheckRuns,
)
from tests.publish_run_review_fakes import (
    DescriptionBadges as DescriptionBadges,
)
from tests.publish_run_review_fakes import (
    GitLabReviews as GitLabReviews,
)
from tests.publish_run_review_fakes import (
    Reviews as Reviews,
)
from tests.publish_run_review_fakes import (
    Store as Store,
)
from tests.publish_run_review_fakes import (
    Trace as Trace,
)
from tests.publish_run_review_fakes import (
    Uow as Uow,
)
from tests.publish_run_review_fakes import (
    context as context,
)
from tests.publish_run_review_fakes import (
    gitlab_context as gitlab_context,
)
from tests.publish_run_review_fakes import (
    run as run,
)


def test_publication_succeeds_with_one_trace_record_and_a_neutral_check_run() -> None:
    store = Store(context())
    reviews = Reviews([SubmittedReview(501, (9001,))])
    trace, check_runs = run(store, reviews)

    assert store.state == "succeeded"
    assert store.completed == [(501, (9001,), ())]
    assert reviews.submissions[0].commit_sha == HEAD
    assert reviews.submissions[0].event == "COMMENT"
    assert trace.records == [
        (
            "github.publish_review",
            {
                "head_sha": HEAD,
                "findings_hash": HASH,
                "review_event": "COMMENT",
                "inline_count": 1,
                "try": 1,
            },
            {"github_review_id": 501},
        )
    ]
    assert [(v.status, v.conclusion, v.title) for v in check_runs.views] == [
        ("completed", "neutral", "AI-ревью: blocking")
    ]


def test_stale_review_event_does_not_publish() -> None:
    store = Store(context(review_event="REQUEST_CHANGES"))
    reviews = Reviews([SubmittedReview(501, (9001,))])

    trace, check_runs = run(store, reviews)

    assert store.state == "publishing"
    assert store.completed == []
    assert reviews.submissions == []
    assert trace.records == []
    assert check_runs.views == []


def test_matching_review_event_publishes_the_saved_event() -> None:
    store = Store(context(review_event="REQUEST_CHANGES"))
    reviews = Reviews([SubmittedReview(501, (9001,))])
    pointer = ReviewPublishPointer(RUN, HEAD, HASH, "REQUEST_CHANGES")

    trace, _ = run(store, reviews, pointer=pointer)

    assert store.state == "succeeded"
    assert reviews.submissions[0].event == "REQUEST_CHANGES"
    assert trace.records[0][1]["review_event"] == "REQUEST_CHANGES"


def test_request_changes_publication_traces_the_event_the_check_run_reads_back() -> None:
    store = Store(context())
    reviews = Reviews([SubmittedReview(501, (9001,))])
    pointer = replace(POINTER, review_event="REQUEST_CHANGES")
    trace, _ = run(store, reviews, pointer=pointer)

    assert reviews.submissions[0].event == "REQUEST_CHANGES"
    # check_run_report reads the event of the accepted publication back (PS §7).
    assert [
        (tool, request["review_event"], response) for tool, request, response in trace.records
    ] == [("github.publish_review", "REQUEST_CHANGES", {"github_review_id": 501})]


def test_failed_request_changes_publication_never_fails_the_check_run() -> None:
    store = Store(context())
    reviews = Reviews([PublishError("forbidden", "no access", http_status=403)])
    pointer = replace(POINTER, review_event="REQUEST_CHANGES")
    _, check_runs = run(store, reviews, pointer=pointer)

    assert store.state == "failed"
    assert [(v.status, v.conclusion) for v in check_runs.views] == [("completed", "neutral")]


def test_coordinate_fallback_with_no_inline_findings_fails_after_one_retry() -> None:
    store = Store(context(findings=()))
    reviews = Reviews(
        [
            PublishError("coordinates", "line outside diff", http_status=422),
            PublishError("coordinates", "line outside diff", http_status=422),
        ]
    )
    run(store, reviews)

    assert store.state == "failed"
    assert store.error_code == "github_publish_failed"
    assert len(reviews.submissions) == 2
    assert reviews.submissions[1].body.count("## Inline findings") == 0


def test_coordinate_422_moves_inline_findings_into_the_body_once() -> None:
    store = Store(context())
    reviews = Reviews(
        [
            PublishError("coordinates", "line outside diff", http_status=422),
            SubmittedReview(7, ()),
        ]
    )
    trace, _ = run(store, reviews)

    assert store.state == "succeeded"
    assert store.completed == [(7, (), (FINDING_ID,))]
    assert reviews.submissions[1].findings == ()
    assert "`src/app.py:3`" in reviews.submissions[1].body
    assert [record[1]["try"] for record in trace.records] == [1, 2]


def test_stale_commit_422_cancels_as_superseded() -> None:
    store = Store(context())
    run(store, Reviews([PublishError("stale_commit", "commit_id", http_status=422)]))
    assert (store.state, store.error_code) == ("cancelled", "superseded")


def test_a_succeeded_github_review_asks_for_the_description_badge_even_when_it_fails() -> None:
    store = Store(context())
    badges = DescriptionBadges(RuntimeError("badge down"))

    run(store, Reviews([SubmittedReview(501, (9001,))]), badges=badges)

    assert store.state == "succeeded"
    assert badges.runs == [RUN]


def test_a_failed_github_publication_does_not_ask_for_the_description_badge() -> None:
    store = Store(context())
    badges = DescriptionBadges()

    run(store, Reviews([PublishError("forbidden", "no", http_status=403)]), badges=badges)

    assert store.state == "failed"
    assert badges.runs == []


def test_a_gitlab_publication_does_not_ask_for_the_description_badge() -> None:
    store = Store(gitlab_context(review_body=STORED_BODY))
    badges = DescriptionBadges()
    gitlab = GitLabReviews([SubmittedReview(880, (4242,))], store)

    run(store, None, gitlab=gitlab, badges=badges)

    assert store.state == "succeeded"
    assert badges.runs == []


def test_forbidden_fails_without_retry() -> None:
    store = Store(context())
    trace, check_runs = run(store, Reviews([PublishError("forbidden", "no", http_status=403)]))
    assert (store.state, store.error_code) == ("failed", "github_forbidden")
    assert len(trace.records) == 1
    assert check_runs.views[-1].conclusion == "neutral"


def test_server_errors_retry_three_times_with_spec_pauses_then_fail() -> None:
    store = Store(context())
    error = PublishError("retryable", "bad gateway", http_status=502)
    sleeps: list[float] = []
    trace, _ = run(store, Reviews([error, error, error, error]), sleeps)

    assert (store.state, store.error_code) == ("failed", "github_publish_failed")
    assert sleeps == [2.0, 8.0, 30.0]
    assert len(trace.records) == 4
    assert trace.records[0][2] == {"error": {"http_status": 502, "message": "bad gateway"}}


def test_retry_after_up_to_sixty_seconds_replaces_the_pause() -> None:
    store = Store(context())
    limited = PublishError(
        "retryable", "secondary limit", http_status=403, retry_after=timedelta(seconds=45)
    )
    sleeps: list[float] = []
    run(store, Reviews([limited, SubmittedReview(1, (2,))]), sleeps)
    assert sleeps == [45.0]
    assert store.state == "succeeded"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"pr_open": False}, "pr_closed"),
        ({"pr_head_sha": "c" * 40}, "superseded"),
        ({"cancel_requested": True}, "cancelled_by_user"),
    ],
)
def test_publisher_cancels_before_post(change: dict[str, Any], reason: str) -> None:
    store = Store(context(**change))
    reviews = Reviews([])
    run(store, reviews)
    assert (store.state, store.error_code) == ("cancelled", reason)
    assert reviews.submissions == []


def test_redelivery_after_success_does_not_post_again() -> None:
    store = Store(context(), state="succeeded")
    reviews = Reviews([])
    trace, _ = run(store, reviews)
    assert reviews.submissions == [] and trace.records == []


def _json(request: httpx.Request) -> Any:
    return json.loads(request.content) if request.content else None


def test_github_review_gateway_reuses_a_review_already_posted_for_the_hash() -> None:
    calls: list[tuple[str, str]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path.endswith("/pulls/7/reviews") and request.method == "GET":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 55,
                        "commit_id": HEAD,
                        "user": {"login": "reviewer[bot]", "type": "Bot"},
                        "body": f"x\n\n<!-- ai-review findings_hash={HASH} -->",
                    }
                ],
            )
        if request.url.path.endswith("/reviews/55/comments"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 900,
                        "path": FINDING.path,
                        "line": FINDING.line,
                        "body": "**Wrong branch**\n\nThe branch is inverted.",
                    }
                ],
            )
        raise AssertionError(f"unexpected {request.method} {request.url}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    submission = ReviewSubmission(17, "octo/repo", 7, HEAD, "COMMENT", "body", (FINDING,), HASH)

    assert asyncio.run(
        gateway.submit_review(submission, checkpoint=provider_checkpoint)
    ) == SubmittedReview(55, (900,), posted_inline_finding_ids=frozenset({FINDING_ID}))
    assert ("POST", "/repos/octo/repo/pulls/7/reviews") not in calls


@pytest.mark.parametrize(
    ("status", "body", "headers", "kind"),
    [
        (
            422,
            {"message": "Unprocessable", "errors": ["Line must be part of the diff"]},
            {},
            "coordinates",
        ),
        (422, {"message": "commit_id is not part of the pull request"}, {}, "stale_commit"),
        (403, {"message": "Resource not accessible"}, {}, "forbidden"),
        (404, {"message": "Not Found"}, {}, "forbidden"),
        (403, {"message": "secondary"}, {"Retry-After": "30"}, "retryable"),
        (502, {"message": "Bad Gateway"}, {}, "retryable"),
    ],
)
def test_github_review_gateway_classifies_publication_errors(
    status: int, body: dict[str, Any], headers: dict[str, str], kind: str
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": HEAD}})
        if request.method == "GET":
            return httpx.Response(200, json=[])
        payload = _json(request)
        assert payload["commit_id"] == HEAD
        assert payload["comments"][0]["side"] == "RIGHT"
        return httpx.Response(status, json=body, headers=headers)

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    submission = ReviewSubmission(17, "octo/repo", 7, HEAD, "COMMENT", "body", (FINDING,), HASH)
    with pytest.raises(PublishError) as raised:
        asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint))
    assert raised.value.kind == kind


def test_check_run_gateway_creates_once_then_updates_the_same_check_run() -> None:
    created: dict[str, Any] = {}
    requests: list[tuple[str, str, Any]] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append((request.method, request.url.path, _json(request)))
        if request.method == "GET":
            runs = [{"id": 31, "external_id": str(RUN)}] if created else []
            return httpx.Response(200, json={"total_count": len(runs), "check_runs": runs})
        if request.method == "POST":
            created.update(_json(request))
            return httpx.Response(201, json={"id": 31})
        return httpx.Response(200, json={"id": 31})

    gateway = GitHubCheckRunGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    target = CheckRunTarget(17, "octo/repo", HEAD, RUN)
    asyncio.run(
        gateway.upsert(
            target,
            CheckRunView("in_progress", None, "t", "попытка 1 из 3"),
            checkpoint=provider_checkpoint,
        )
    )
    asyncio.run(
        gateway.upsert(
            target,
            CheckRunView("completed", "neutral", "t", "done"),
            checkpoint=provider_checkpoint,
        )
    )

    methods = [(method, path) for method, path, _ in requests]
    assert methods == [
        ("GET", f"/repos/octo/repo/commits/{HEAD}/check-runs"),
        ("POST", "/repos/octo/repo/check-runs"),
        ("GET", f"/repos/octo/repo/commits/{HEAD}/check-runs"),
        ("PATCH", "/repos/octo/repo/check-runs/31"),
    ]
    assert created["external_id"] == str(RUN)
    assert created["status"] == "in_progress" and "conclusion" not in created
    assert requests[3][2]["conclusion"] == "neutral"


def _check_run_bodies(details_url: str | None) -> dict[str, Any]:
    """Create then update one check-run; return the POST and PATCH bodies by method."""
    bodies: dict[str, Any] = {}

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            runs = [{"id": 31, "external_id": str(RUN)}] if "POST" in bodies else []
            return httpx.Response(200, json={"total_count": len(runs), "check_runs": runs})
        bodies[request.method] = _json(request)
        return httpx.Response(201 if request.method == "POST" else 200, json={"id": 31})

    gateway = GitHubCheckRunGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    target = CheckRunTarget(17, "octo/repo", HEAD, RUN)
    for view in (
        CheckRunView("in_progress", None, "t", "попытка 1 из 3", details_url=details_url),
        CheckRunView("completed", "neutral", "t", "done", details_url=details_url),
    ):
        asyncio.run(gateway.upsert(target, view, checkpoint=provider_checkpoint))
    assert set(bodies) == {"POST", "PATCH"}
    return bodies


def test_check_run_gateway_sends_the_run_link_as_details_url_on_create_and_update() -> None:
    bodies = _check_run_bodies(f"https://review.example/runs/{RUN}")

    assert bodies["POST"]["details_url"] == (
        "https://review.example/runs/11111111-1111-1111-1111-111111111111"
    )
    assert bodies["PATCH"]["details_url"] == (
        "https://review.example/runs/11111111-1111-1111-1111-111111111111"
    )


def test_check_run_gateway_omits_details_url_without_a_run_link() -> None:
    bodies = _check_run_bodies(None)

    assert "details_url" not in bodies["POST"]
    assert "details_url" not in bodies["PATCH"]


class _Tokens:
    async def get_installation_access_token(self, installation_external_id: int) -> str:
        assert installation_external_id == 17
        return "token"


def test_failed_comment_read_is_retried_and_finds_the_posted_review() -> None:
    posts: list[str] = []
    comment_reads: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST":
            posts.append(path)
            return httpx.Response(200, json={"id": 55})
        if path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": HEAD}})
        if path.endswith("/pulls/7/reviews"):
            body = f"x\n\n<!-- ai-review findings_hash={HASH} -->"
            found = (
                [
                    {
                        "id": 55,
                        "commit_id": HEAD,
                        "user": {"login": "reviewer[bot]", "type": "Bot"},
                        "body": body,
                    }
                ]
                if posts
                else []
            )
            return httpx.Response(200, json=found)
        comment_reads.append(1)
        if len(comment_reads) == 1:
            return httpx.Response(502, json={"message": "Bad Gateway"})
        return httpx.Response(
            200,
            json=[
                {
                    "id": 900,
                    "path": FINDING.path,
                    "line": FINDING.line,
                    "body": "**Wrong branch**\n\nThe branch is inverted.",
                }
            ],
        )

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    submission = ReviewSubmission(17, "octo/repo", 7, HEAD, "COMMENT", "body", (FINDING,), HASH)

    with pytest.raises(PublishError) as raised:
        asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint))
    assert raised.value.kind == "retryable"
    assert asyncio.run(
        gateway.submit_review(submission, checkpoint=provider_checkpoint)
    ) == SubmittedReview(55, (900,), posted_inline_finding_ids=frozenset({FINDING_ID}))
    assert len(posts) == 1


def test_review_gateway_does_not_post_on_a_head_that_moved_on_github() -> None:
    posts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            posts.append(request.url.path)
            return httpx.Response(200, json={"id": 1})
        if request.url.path.endswith("/pulls/7/reviews"):
            return httpx.Response(200, json=[])
        if request.url.path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": "c" * 40}})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    submission = ReviewSubmission(17, "octo/repo", 7, HEAD, "COMMENT", "body", (FINDING,), HASH)

    with pytest.raises(PublishError) as raised:
        asyncio.run(gateway.submit_review(submission, checkpoint=provider_checkpoint))
    assert raised.value.kind == "stale_commit"
    assert posts == []


@pytest.mark.parametrize("github_configured", [False, True])
def test_gitlab_publication_posts_the_stored_overview_and_skips_the_check_run(
    github_configured: bool,
) -> None:
    store = Store(gitlab_context(review_body=STORED_BODY))
    gitlab = GitLabReviews([SubmittedReview(880, (4242,))], store)
    trace, check_runs = run(store, Reviews([]) if github_configured else None, gitlab=gitlab)

    assert store.state == "succeeded"
    assert store.completed == [(880, (), ())]
    assert [(call[0].body, call[1]) for call in gitlab.calls] == [(STORED_BODY, PROJECT_ID)]
    assert gitlab.inlines == [("src/app.py", 3)]
    assert gitlab.summaries == [STORED_BODY]
    assert "**Verdict:** blocking" in gitlab.summaries[0]
    assert (
        "**Risk summary:** critical: 0, high: 1, medium: 0, low: 0, info: 0" in gitlab.summaries[0]
    )
    assert "**Checked files:**" in gitlab.summaries[0]
    assert check_runs.views == []
    assert trace.records == [
        (
            "gitlab.publish_review",
            {
                "head_sha": HEAD,
                "findings_hash": HASH,
                "review_event": "COMMENT",
                "inline_count": 1,
                "try": 1,
            },
            {"gitlab_review_id": 880},
        )
    ]


def test_gitlab_execute_again_with_the_same_hash_does_not_post_again() -> None:
    store = Store(gitlab_context(review_body=STORED_BODY))
    gitlab = GitLabReviews(
        [SubmittedReview(880, (4242,)), SubmittedReview(881, (4243,))],
        store,
    )
    run(store, Reviews([]), gitlab=gitlab)
    trace, check_runs = run(store, Reviews([]), gitlab=gitlab)

    assert gitlab.inlines == [("src/app.py", 3)]
    assert gitlab.summaries == [STORED_BODY]
    assert len(gitlab.results) == 1
    assert store.completed == [(880, (), ())]
    assert trace.records == []
    assert check_runs.views == []


def test_unset_gitlab_token_leaves_the_run_publishing_without_an_http_call(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = Store(gitlab_context(review_body=STORED_BODY))
    github = Reviews([SubmittedReview(1, (2,))])
    with caplog.at_level(logging.WARNING):
        trace, check_runs = run(store, github)

    assert store.state == "publishing"
    assert store.completed == []
    assert github.submissions == []
    assert trace.records == []
    assert check_runs.views == []
    assert "GitLab publication is not configured" in caplog.text
    assert "GitHub App is not configured" not in caplog.text

    neither = Store(gitlab_context(review_body=STORED_BODY))
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        trace, check_runs = run(neither, None)
    assert neither.state == "publishing"
    assert trace.records == []
    assert check_runs.views == []
    assert "GitLab publication is not configured" in caplog.text
    assert "GitHub App" not in caplog.text


def test_unset_github_gateway_leaves_the_run_publishing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = Store(context())
    with caplog.at_level(logging.WARNING):
        trace, check_runs = run(store, None)

    assert store.state == "publishing"
    assert store.completed == []
    assert trace.records == []
    assert check_runs.views == []
    assert "GitHub App is not configured" in caplog.text


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"pr_open": False}, "pr_closed"),
        ({"pr_head_sha": "c" * 40}, "superseded"),
        ({"cancel_requested": True}, "cancelled_by_user"),
    ],
)
def test_gitlab_publisher_cancels_before_post_without_a_check_run(
    change: dict[str, Any], reason: str
) -> None:
    store = Store(gitlab_context(**change))
    gitlab = GitLabReviews([], store)
    trace, check_runs = run(store, Reviews([]), gitlab=gitlab)

    assert (store.state, store.error_code) == ("cancelled", reason)
    assert gitlab.calls == []
    assert gitlab.summaries == []
    assert trace.records == []
    assert check_runs.views == []


def test_gitlab_stale_commit_cancels_as_superseded_without_a_check_run() -> None:
    store = Store(gitlab_context())
    gitlab = GitLabReviews([PublishError("stale_commit", "head moved", http_status=400)], store)
    trace, check_runs = run(store, Reviews([]), gitlab=gitlab)

    assert (store.state, store.error_code) == ("cancelled", "superseded")
    assert gitlab.summaries == []
    assert check_runs.views == []
    assert [record[0] for record in trace.records] == ["gitlab.publish_review"]


def test_gitlab_forbidden_stores_gitlab_forbidden_and_skips_the_check_run() -> None:
    store = Store(gitlab_context())
    gitlab = GitLabReviews([PublishError("forbidden", "no", http_status=403)], store)
    trace, check_runs = run(store, Reviews([]), gitlab=gitlab)

    assert (store.state, store.error_code) == ("failed", "gitlab_forbidden")
    assert check_runs.views == []
    assert gitlab.summaries == []
    assert trace.records[0][0] == "gitlab.publish_review"


def test_gitlab_retryable_failures_store_gitlab_publish_failed() -> None:
    store = Store(gitlab_context())
    error = PublishError("retryable", "bad gateway", http_status=502)
    gitlab = GitLabReviews([error, error, error, error], store)
    sleeps: list[float] = []
    trace, check_runs = run(store, Reviews([]), sleeps, gitlab)

    assert (store.state, store.error_code) == ("failed", "gitlab_publish_failed")
    assert sleeps == [2.0, 8.0, 30.0]
    assert len(trace.records) == 4
    assert {record[0] for record in trace.records} == {"gitlab.publish_review"}
    assert check_runs.views == []


def test_gitlab_coordinate_failure_moves_only_unposted_findings() -> None:
    other = PublishedFinding(
        path="src/other.py",
        line=9,
        start_line=None,
        severity="medium",
        category="correctness",
        title="Narrow check",
        body="The guard is too wide.",
        suggestion=None,
        confidence=0.8,
        rule_name=None,
        finding_id=OTHER_FINDING_ID,
    )
    store = Store(gitlab_context(findings=(FINDING, other)))
    gitlab = GitLabReviews(
        [
            PublishError("coordinates", "line outside diff", http_status=400, unposted=(other,)),
            SubmittedReview(880, ()),
        ],
        store,
    )
    _, check_runs = run(store, Reviews([]), gitlab=gitlab)

    assert store.state == "succeeded"
    assert gitlab.calls[1][0].findings == ()
    assert "`src/other.py:9`" in gitlab.calls[1][0].body
    assert "`src/app.py:3`" not in gitlab.calls[1][0].body
    assert store.inline_placement[FINDING_ID] is True
    assert store.inline_placement[OTHER_FINDING_ID] is False
    assert store.completed[-1][2] == (OTHER_FINDING_ID,)
    assert check_runs.views == []


def test_partial_coordinate_fallback_keeps_posted_inline_for_check_run_counts() -> None:
    other = PublishedFinding(
        path="src/other.py",
        line=9,
        start_line=None,
        severity="medium",
        category="correctness",
        title="Narrow check",
        body="The guard is too wide.",
        suggestion=None,
        confidence=0.8,
        rule_name=None,
        finding_id=OTHER_FINDING_ID,
    )
    store = Store(context(findings=(FINDING, other)))
    reviews = Reviews(
        [
            PublishError("coordinates", "line outside diff", http_status=422, unposted=(other,)),
            SubmittedReview(7, (900,)),
        ]
    )
    _, check_runs = run(store, reviews)

    assert store.inline_placement[FINDING_ID] is True
    assert store.inline_placement[OTHER_FINDING_ID] is False
    assert check_runs.views[-1].summary is not None
    assert "inline: 1" in check_runs.views[-1].summary
    assert "в теле ревью: 1" in check_runs.views[-1].summary


def test_github_redelivery_after_failed_complete_restores_body_only_placement() -> None:
    """Body-only fallback + crash before commit; redelivery reads 0 comments → all in body."""
    posts = 0
    marker = f"<!-- ai-review findings_hash={HASH} -->"

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        path = request.url.path
        if request.method == "GET" and path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": HEAD}})
        if request.method == "GET" and path.endswith("/pulls/7/reviews"):
            if posts >= 2:
                return httpx.Response(
                    200,
                    json=[
                        {
                            "id": 55,
                            "commit_id": HEAD,
                            "user": {"login": "reviewer[bot]", "type": "Bot"},
                            "body": f"summary\n\n{marker}",
                        }
                    ],
                )
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.endswith("/reviews/55/comments"):
            return httpx.Response(200, json=[])
        if request.method == "POST" and path.endswith("/reviews"):
            posts += 1
            if posts == 1:
                return httpx.Response(
                    422,
                    json={
                        "message": "Unprocessable",
                        "errors": ["Line must be part of the diff"],
                    },
                )
            return httpx.Response(200, json={"id": 55})
        raise AssertionError(f"unexpected {request.method} {request.url}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    store = Store(context(), fail_complete_once=True)
    trace, check_runs = Trace(), CheckRuns()

    async def publish() -> None:
        await PublishRunReview(
            uow_factory=lambda: Uow(store),
            reviews=gateway,
            check_runs=check_runs,
            trace=trace,
            now=lambda: NOW,
        ).execute(POINTER)

    with pytest.raises(RuntimeError, match="simulated crash"):
        asyncio.run(publish())

    assert store.state == "publishing"
    assert store.inline_placement[FINDING_ID] is True
    assert posts == 2

    asyncio.run(publish())

    assert store.state == "succeeded"
    assert posts == 2
    assert store.inline_placement[FINDING_ID] is False
    assert store.completed[-1][2] == (FINDING_ID,)
    assert check_runs.views[-1].summary is not None
    assert "inline: 0" in check_runs.views[-1].summary
    assert "в теле ревью: 1" in check_runs.views[-1].summary


def test_unsupported_provider_stays_publishing_without_a_gateway_call() -> None:
    store = Store(context(provider="bitbucket"))
    reviews = Reviews([])
    trace, check_runs = run(store, reviews)

    assert store.state == "publishing"
    assert reviews.submissions == []
    assert trace.records == []
    assert check_runs.views == []


def test_worker_never_uses_a_legacy_process_pat_for_installed_publication() -> None:
    from app.worker import WorkerSettings

    env = {"DATABASE_URL": "postgresql+psycopg://test", "RABBITMQ_URL": "amqp://test"}
    assert WorkerSettings.from_environment(env).gitlab is None
    assert (
        WorkerSettings.from_environment(
            {
                **env,
                "GITLAB_TOKEN": "glpat-test",
                "GITLAB_BASE_URL": "https://gitlab.example",
            }
        ).gitlab
        is None
    )


def test_unconfigured_gitlab_uses_safe_readiness_log(caplog: pytest.LogCaptureFixture) -> None:
    store = Store(context(provider="gitlab"))
    asyncio.run(
        PublishRunReview(
            uow_factory=lambda: Uow(store), reviews=None, check_runs=None, trace=Trace()
        ).execute(POINTER)
    )
    assert "GitLab publication is not configured" in caplog.text
    assert "GITLAB_TOKEN" not in caplog.text


def test_moved_to_body_finding_ids_preserves_deterministic_submission_order() -> None:
    from app.modules.reviews.application.publish_run_review import _moved_to_body_finding_ids

    ids = (
        UUID("ffffffff-ffff-ffff-ffff-ffffffffffff"),
        UUID("11111111-1111-1111-1111-111111111111"),
        UUID("99999999-9999-9999-9999-999999999999"),
        UUID("33333333-3333-3333-3333-333333333333"),
    )
    findings = tuple(
        PublishedFinding(
            path="src/app.py",
            line=index + 1,
            start_line=None,
            severity="medium",
            category="correctness",
            title=f"Issue {index}",
            body="Details",
            suggestion=None,
            confidence=0.8,
            rule_name=None,
            finding_id=finding_id,
        )
        for index, finding_id in enumerate(ids)
    )

    result = _moved_to_body_finding_ids(
        findings,
        fallback_moved=(ids[0],),
        posted_inline=frozenset({ids[1]}),
    )

    assert result == (ids[0], ids[2], ids[3])


def test_ambiguous_post_timeout_blocks_blind_repost_and_ends_outcome_unknown() -> None:
    """After outcome_unknown=True, retries set allow_post=False and fail outcome_unknown."""
    store = Store(context())
    reviews = Reviews(
        [
            PublishError("retryable", "read timeout", outcome_unknown=True),
            PublishError("retryable", "get reviews timeout"),
            PublishError("retryable", "get reviews timeout"),
            PublishError("retryable", "get reviews timeout"),
        ]
    )
    sleeps: list[float] = []
    trace, check_runs = run(store, reviews, sleeps)

    assert (store.state, store.error_code) == ("failed", "publication_outcome_unknown")
    assert [sub.allow_post for sub in reviews.submissions] == [True, False, False, False]
    assert sleeps == [2.0, 8.0, 30.0]
    assert len(trace.records) == 4
    assert check_runs.views[-1].conclusion == "neutral"


def test_ambiguous_post_timeout_followed_by_found_review_succeeds() -> None:
    """If recovery GET finds the review after an ambiguous POST timeout, publication succeeds."""
    store = Store(context())
    reviews = Reviews(
        [
            PublishError("retryable", "read timeout", outcome_unknown=True),
            SubmittedReview(77, (901,), posted_inline_finding_ids=frozenset({FINDING_ID})),
        ]
    )
    run(store, reviews, [])

    assert store.state == "succeeded"
    assert [sub.allow_post for sub in reviews.submissions] == [True, False]
    assert store.completed == [(77, (901,), ())]


@pytest.mark.parametrize("status_code", [403, 404])
def test_forbidden_on_recovery_after_unknown_outcome_keeps_outcome_unknown(
    status_code: int,
) -> None:
    """403/404 on recovery GET after an ambiguous POST keeps publication_outcome_unknown (#732)."""
    store = Store(context())
    reviews = Reviews(
        [
            PublishError("retryable", "read timeout", outcome_unknown=True),
            PublishError("forbidden", f"GitHub returned {status_code}", http_status=status_code),
        ]
    )
    run(store, reviews, [])

    assert (store.state, store.error_code) == ("failed", "publication_outcome_unknown")
    assert [sub.allow_post for sub in reviews.submissions] == [True, False]
    assert f"{status_code}" in (store.error_message or "")


def test_post_502_never_reposts_and_ends_publication_outcome_unknown() -> None:
    """502 on POST sets allow_post=False even if GET /reviews still returns empty (#732)."""
    posts = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        path = request.url.path
        if request.method == "GET" and path.endswith("/pulls/7/reviews"):
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": HEAD}})
        if request.method == "POST" and path.endswith("/reviews"):
            posts += 1
            return httpx.Response(502, json={"message": "Bad Gateway"})
        raise AssertionError(f"unexpected {request.method} {path}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    store = Store(context())
    run(store, gateway, [])

    assert posts == 1
    assert (store.state, store.error_code) == ("failed", "publication_outcome_unknown")


@pytest.mark.parametrize(
    "retry_reviews_mode",
    ["empty", "timeout", "found_comments_fail"],
)
def test_comments_timeout_after_201_succeeds_with_one_post(retry_reviews_mode: str) -> None:
    """If POST returned 201 and GET /comments fails, Run succeeds with 1 POST and receipt (#732)."""
    posts = 0
    marker = f"<!-- ai-review findings_hash={HASH} -->"

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        path = request.url.path
        if request.method == "GET" and path.endswith("/pulls/7"):
            return httpx.Response(200, json={"head": {"sha": HEAD}})
        if request.method == "GET" and path.endswith("/pulls/7/reviews"):
            if posts == 0 or retry_reviews_mode == "empty":
                return httpx.Response(200, json=[])
            if retry_reviews_mode == "timeout":
                raise httpx.ReadTimeout("reviews timeout", request=request)
            return httpx.Response(200, json=[{"id": 55, "body": f"summary\n\n{marker}"}])
        if request.method == "POST" and path.endswith("/reviews"):
            posts += 1
            return httpx.Response(201, json={"id": 55})
        if request.method == "GET" and path.endswith("/reviews/55/comments"):
            raise httpx.ReadTimeout("comments timeout", request=request)
        raise AssertionError(f"unexpected {request.method} {path}")

    gateway = GitHubPullRequestReviewGateway(
        client=httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ),
        token_provider=_Tokens(),
    )
    store = Store(context())
    run(store, gateway, [])

    assert posts == 1
    assert store.state == "succeeded"
    assert store.error_code is None
    assert store.completed == [(55, (), ())]
