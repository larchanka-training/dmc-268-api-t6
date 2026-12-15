"""PR-level size, file-count, and run-rate limits (INC §7.2, §7.3, §7.5; #314 Part 2)."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from app.modules.integrations.bitbucket.infrastructure.run_http import BitbucketRunHttp
from app.modules.integrations.gitlab.infrastructure.run_http import GitLabRunHttp
from app.modules.reviews.application import get_run_diff, pr_limits, review_context
from app.modules.reviews.application.check_runs import (
    CheckRunReport,
    CheckRunTarget,
    check_run_view,
)
from app.modules.reviews.application.handle_review_run import (
    ClaimedAttempt,
    DeliveryOutcome,
    HandleReviewRun,
)
from app.modules.reviews.application.pr_limits import (
    MAX_BITBUCKET_PR_FILES,
    MAX_DIFF_LINES,
    MAX_GITHUB_PR_FILES,
    MAX_GITLAB_PR_FILES,
    MAX_PR_DIFF_LINES,
    MAX_PR_DIFF_PATCH_BYTES,
    RATE_LIMIT_PR_1H,
    RATE_LIMIT_PR_5M,
    RATE_LIMIT_REPO_1H,
    RATE_LIMIT_REPO_24H,
    RATE_LIMIT_WINDOW_1H,
    RATE_LIMIT_WINDOW_5M,
    RATE_LIMIT_WINDOW_24H,
    RATE_LIMIT_WORKSPACE_1H,
    RATE_LIMIT_WORKSPACE_24H,
    PrDiffSizeAccumulator,
    RateLimitWindowCounts,
    rate_limit_exceeded,
)
from app.modules.reviews.application.prompt_builder import PullRequestMeta
from app.modules.reviews.application.run_failures import (
    KNOWN_ERROR_CODES,
    RETRYABLE_ERROR_CODES,
    RunFailure,
)
from app.modules.reviews.application.vcs_diff import (
    FetchVcsReviewInput,
    PullRequestLocator,
    VcsFile,
    VcsPullRequest,
)
from app.modules.reviews.infrastructure import bitbucket_vcs, github_vcs, gitlab_vcs
from app.modules.reviews.infrastructure.bitbucket_vcs import HttpBitbucketVcsProvider
from app.modules.reviews.infrastructure.github_vcs import HttpGitHubVcsProvider
from app.modules.reviews.infrastructure.gitlab_vcs import HttpGitLabVcsProvider
from tests.github_vcs_payload_fakes import _BASE, _HEAD, _pull_payload
from tests.gitlab_run_fakes import INPUT as GL_INPUT
from tests.gitlab_run_fakes import POLICY as GL_POLICY
from tests.gitlab_run_fakes import Credentials as GitLabCredentials
from tests.gitlab_run_fakes import Router as GitLabRouter
from tests.gitlab_run_fakes import reply as gl_reply
from tests.installation_onboarding_fakes import provider_checkpoint
from tests.review_run_worker_fakes import (
    RUN,
    CheckRuns,
    FakeRun,
    RetryQueue,
    Selection,
)
from tests.review_run_worker_fakes import (
    handler as make_handler,
)
from tests.test_bitbucket_vcs import BASE as BB_BASE
from tests.test_bitbucket_vcs import HEAD as BB_HEAD
from tests.test_bitbucket_vcs import PREFIX as BB_PREFIX
from tests.test_bitbucket_vcs import TARGET as BB_TARGET
from tests.test_bitbucket_vcs import Credentials as BitbucketCredentials
from tests.test_bitbucket_vcs import _locator as bb_locator
from tests.test_bitbucket_vcs import _pr as bb_pr
from tests.test_gitlab_vcs import checkpoint as gl_checkpoint
from tests.test_gitlab_vcs import detail as gl_detail

ROOT = Path(__file__).resolve().parents[1]
_BLOB = "c" * 40


class _GitHubTokens:
    async def get_installation_access_token(self, installation_external_id: int) -> str:
        assert installation_external_id == 17
        return "ghs_test_token"


def _github_file(
    filename: str,
    *,
    additions: int = 1,
    deletions: int = 0,
    patch: str | None = "@@ -0,0 +1,1 @@\n+x\n",
) -> dict[str, object]:
    return {
        "filename": filename,
        "status": "added",
        "sha": _BLOB,
        "additions": additions,
        "deletions": deletions,
        "changes": additions + deletions,
        "patch": patch,
    }


def _run_through_worker(
    pipeline_coro: Any,
    *,
    run: FakeRun | None = None,
    selection_matches: bool = True,
) -> tuple[DeliveryOutcome, FakeRun, RetryQueue, CheckRuns, list[str]]:
    fake_run = run or FakeRun()
    retries = RetryQueue()
    checks = CheckRuns()
    llm_calls: list[str] = []

    async def pipeline(claimed: ClaimedAttempt) -> bool:
        return bool(await pipeline_coro(claimed, llm_calls))

    worker: HandleReviewRun = make_handler(
        fake_run,
        pipeline,
        check_runs=checks,
        retry=retries,
        selection=Selection(selection_matches),
    )
    outcome = asyncio.run(worker.execute(RUN))
    return outcome, fake_run, retries, checks, llm_calls


def test_pr_limit_constants_share_one_source_of_truth() -> None:
    """AC3: diff ingestion, snapshot, and context builder read one constant per limit."""
    assert get_run_diff.MAX_DIFF_LINES == MAX_DIFF_LINES == 3_000
    assert review_context.MAX_DIFF_LINES is get_run_diff.MAX_DIFF_LINES
    assert review_context.MAX_DIFF_LINES is pr_limits.MAX_DIFF_LINES
    assert github_vcs._MAX_FILES == MAX_GITHUB_PR_FILES == 3_000
    assert bitbucket_vcs._MAX_FILES == MAX_BITBUCKET_PR_FILES == 200
    assert gitlab_vcs._MAX_FILES == MAX_GITLAB_PR_FILES == 200
    assert MAX_PR_DIFF_LINES == 100_000
    assert MAX_PR_DIFF_PATCH_BYTES == 20 * 1024 * 1024
    assert RATE_LIMIT_PR_5M == 3
    assert RATE_LIMIT_PR_1H == 10
    assert RATE_LIMIT_REPO_1H == 30
    assert RATE_LIMIT_REPO_24H == 100
    assert RATE_LIMIT_WORKSPACE_1H == 120
    assert RATE_LIMIT_WORKSPACE_24H == 500
    assert timedelta(minutes=5) == RATE_LIMIT_WINDOW_5M
    assert timedelta(hours=1) == RATE_LIMIT_WINDOW_1H
    assert timedelta(hours=24) == RATE_LIMIT_WINDOW_24H
    assert {"too_many_files", "pr_diff_too_large"} <= KNOWN_ERROR_CODES
    assert {"too_many_files", "pr_diff_too_large"}.isdisjoint(RETRYABLE_ERROR_CODES)


def test_github_too_many_files_fails_without_retry_or_llm_call() -> None:
    """GitHub PR >3000 files fails terminally with too_many_files and 0 llm.call entries."""
    requested_paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        assert request.url.path.endswith("/pulls/7")
        return httpx.Response(200, json=_pull_payload(changed_files=MAX_GITHUB_PR_FILES + 1))

    async def pipeline(claimed: ClaimedAttempt, llm_calls: list[str]) -> bool:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond), base_url="https://api.github.test"
        ) as client:
            provider = HttpGitHubVcsProvider(client=client, token_provider=_GitHubTokens())
            await FetchVcsReviewInput(provider, checkpoint=provider_checkpoint).execute(
                PullRequestLocator(17, "octo/repo", 7), _HEAD, _BASE
            )
        llm_calls.append("llm.call")
        return True

    outcome, run, retries, checks, llm_calls = _run_through_worker(pipeline)

    assert outcome is DeliveryOutcome.ACK
    assert run.state == "failed"
    assert run.error_code == "too_many_files"
    assert retries.published == []
    assert llm_calls == []
    assert requested_paths == ["/repos/octo/repo/pulls/7"]
    assert checks.views[-1].status == "completed"
    assert checks.views[-1].conclusion == "neutral"
    assert checks.views[-1].title == "AI-ревью не выполнено"
    assert "`too_many_files`:" in checks.views[-1].summary


def test_bitbucket_too_many_files_fails_without_retry_or_llm_call() -> None:
    """Bitbucket PR >200 files fails terminally with too_many_files (not legacy code)."""
    requested_paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        if request.url.path == f"{BB_PREFIX}/pullrequests/7":
            return httpx.Response(200, json=bb_pr())
        if request.url.path == f"{BB_PREFIX}/diffstat/{BB_HEAD}..{BB_BASE}":
            return httpx.Response(200, json={"size": MAX_BITBUCKET_PR_FILES + 1, "values": []})
        raise AssertionError(request.url.path)

    async def pipeline(claimed: ClaimedAttempt, llm_calls: list[str]) -> bool:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            vcs = HttpBitbucketVcsProvider(
                http=BitbucketRunHttp(client, BitbucketCredentials(), BB_TARGET),
                locator=bb_locator(),
            )
            await FetchVcsReviewInput(vcs, checkpoint=provider_checkpoint).execute(
                bb_locator(), BB_HEAD, BB_BASE
            )
        llm_calls.append("llm.call")
        return True

    outcome, run, retries, _checks, llm_calls = _run_through_worker(pipeline)

    assert outcome is DeliveryOutcome.ACK
    assert run.state == "failed"
    assert run.error_code == "too_many_files"
    assert retries.published == []
    assert llm_calls == []
    assert requested_paths == [
        f"{BB_PREFIX}/pullrequests/7",
        f"{BB_PREFIX}/diffstat/{BB_HEAD}..{BB_BASE}",
    ]


@pytest.mark.parametrize(
    ("changes_count", "expected_code"),
    [
        ("201", "too_many_files"),
        ("200+", "too_many_files"),
        ("1000+", "too_many_files"),
        ("abc", "diff_fetch_failed"),
        ("100+", "diff_fetch_failed"),
    ],
)
def test_gitlab_too_many_files_vs_malformed_response(
    changes_count: str, expected_code: str
) -> None:
    """GitLab >200 / '1000+' fails with too_many_files (no retry); garbage stays retryable."""

    async def pipeline(claimed: ClaimedAttempt, llm_calls: list[str]) -> bool:
        router = GitLabRouter()
        router.canonical["changes_count"] = changes_count
        async with GitLabRunHttp(
            credentials=GitLabCredentials(),
            origin_policy=GL_POLICY,
            transport=httpx.MockTransport(router.response),
        ) as http:
            await FetchVcsReviewInput(
                HttpGitLabVcsProvider(http=http), checkpoint=gl_checkpoint
            ).execute(GL_INPUT.locator, GL_INPUT.head_sha, GL_INPUT.base_sha)
        llm_calls.append("llm.call")
        return True

    outcome, run, retries, _checks, llm_calls = _run_through_worker(pipeline)

    assert outcome is DeliveryOutcome.ACK
    assert llm_calls == []
    if expected_code == "too_many_files":
        assert run.state == "failed"
        assert run.error_code == "too_many_files"
        assert retries.published == []
    else:
        assert run.state == "queued"
        assert len(retries.published) == 1


def test_github_pr_diff_too_large_lines_stops_before_snapshot_even_for_lock_files() -> None:
    """QA-LIM-16c: >100 000 raw lines fails at L2 ingestion even when lines are in lock files."""
    pages_requested: list[int] = []
    snapshot_stored = False

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pulls/7"):
            # Keep meta totals under the cap so pagination itself proves incremental stopping.
            return httpx.Response(
                200,
                json={**_pull_payload(changed_files=200), "additions": 10, "deletions": 0},
            )
        page = int(request.url.params["page"])
        pages_requested.append(page)
        assert page == 1, "pagination must stop before page 2 once 100 000 raw lines are exceeded"
        items = [
            _github_file("package-lock.json", additions=MAX_PR_DIFF_LINES + 1, patch=None),
            *[_github_file(f"src/file_{i}.py", additions=1) for i in range(99)],
        ]
        return httpx.Response(200, json=items)

    async def pipeline(claimed: ClaimedAttempt, llm_calls: list[str]) -> bool:
        nonlocal snapshot_stored
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond), base_url="https://api.github.test"
        ) as client:
            provider = HttpGitHubVcsProvider(client=client, token_provider=_GitHubTokens())
            await FetchVcsReviewInput(provider, checkpoint=provider_checkpoint).execute(
                PullRequestLocator(17, "octo/repo", 7), _HEAD, _BASE
            )
        snapshot_stored = True
        llm_calls.append("llm.call")
        return True

    outcome, run, retries, checks, llm_calls = _run_through_worker(pipeline)

    assert outcome is DeliveryOutcome.ACK
    assert run.state == "failed"
    assert run.error_code == "pr_diff_too_large"
    assert retries.published == []
    assert snapshot_stored is False
    assert llm_calls == []
    assert pages_requested == [1]
    assert checks.views[-1].conclusion == "neutral"
    assert "`pr_diff_too_large`:" in checks.views[-1].summary


def test_github_pr_diff_too_large_patch_bytes_stops_pagination_incrementally() -> None:
    """QA-LIM-16c: >20 MiB cumulative UTF-8 patch bytes stops pagination before page 2."""
    pages_requested: list[int] = []
    chunk_size = 512 * 1024  # 512 KiB per file; 41 files = 20.5 MiB > 20 MiB.
    big_patch = "@@ -0,0 +1,1 @@\n+" + ("a" * (chunk_size - 17)) + "\n"

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/pulls/7"):
            return httpx.Response(
                200,
                json={**_pull_payload(changed_files=150), "additions": 150, "deletions": 0},
            )
        page = int(request.url.params["page"])
        pages_requested.append(page)
        assert page == 1, "pagination must stop on page 1 when patch bytes exceed 20 MiB"
        return httpx.Response(
            200,
            json=[
                _github_file(f"src/big_{i}.py", additions=1, patch=big_patch) for i in range(100)
            ],
        )

    async def pipeline(claimed: ClaimedAttempt, llm_calls: list[str]) -> bool:
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(respond), base_url="https://api.github.test"
        ) as client:
            provider = HttpGitHubVcsProvider(client=client, token_provider=_GitHubTokens())
            await FetchVcsReviewInput(provider, checkpoint=provider_checkpoint).execute(
                PullRequestLocator(17, "octo/repo", 7), _HEAD, _BASE
            )
        llm_calls.append("llm.call")
        return True

    outcome, run, retries, _checks, llm_calls = _run_through_worker(pipeline)

    assert outcome is DeliveryOutcome.ACK
    assert run.state == "failed"
    assert run.error_code == "pr_diff_too_large"
    assert retries.published == []
    assert llm_calls == []
    assert pages_requested == [1]


def test_exact_100000_raw_lines_and_20_mib_boundaries_are_accepted() -> None:
    """QA-LIM-16b: exactly 100 000 raw lines and exactly 20 MiB patch bytes do not fail L2."""
    acc = PrDiffSizeAccumulator()
    acc.add(changes=MAX_PR_DIFF_LINES - 10, patch=None)
    acc.add(changes=10, patch="x" * MAX_PR_DIFF_PATCH_BYTES)
    assert acc.total_lines == MAX_PR_DIFF_LINES
    assert acc.total_patch_bytes == MAX_PR_DIFF_PATCH_BYTES

    with pytest.raises(RunFailure) as line_err:
        acc.add(changes=1, patch=None)
    assert line_err.value.error_code == "pr_diff_too_large"

    acc_bytes = PrDiffSizeAccumulator()
    acc_bytes.add(changes=1, patch="x" * MAX_PR_DIFF_PATCH_BYTES)
    with pytest.raises(RunFailure) as byte_err:
        acc_bytes.add(changes=0, patch="y")
    assert byte_err.value.error_code == "pr_diff_too_large"


def test_bitbucket_pr_diff_too_large_stops_before_patch_reads() -> None:
    """Bitbucket diffstat >100 000 lines fails with pr_diff_too_large before any /diff read."""
    requested_paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requested_paths.append(request.url.path)
        if request.url.path == f"{BB_PREFIX}/pullrequests/7":
            return httpx.Response(200, json=bb_pr())
        if request.url.path == f"{BB_PREFIX}/diffstat/{BB_HEAD}..{BB_BASE}":
            return httpx.Response(
                200,
                json={
                    "size": 2,
                    "page": 1,
                    "pagelen": 100,
                    "values": [
                        {
                            "status": "added",
                            "lines_added": MAX_PR_DIFF_LINES,
                            "lines_removed": 0,
                            "old": None,
                            "new": {"path": "package-lock.json", "size": 100},
                        },
                        {
                            "status": "added",
                            "lines_added": 1,
                            "lines_removed": 0,
                            "old": None,
                            "new": {"path": "src/app.py", "size": 10},
                        },
                    ],
                },
            )
        raise AssertionError(request.url.path)

    async def pipeline(claimed: ClaimedAttempt, llm_calls: list[str]) -> bool:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            vcs = HttpBitbucketVcsProvider(
                http=BitbucketRunHttp(client, BitbucketCredentials(), BB_TARGET),
                locator=bb_locator(),
            )
            await FetchVcsReviewInput(vcs, checkpoint=provider_checkpoint).execute(
                bb_locator(), BB_HEAD, BB_BASE
            )
        llm_calls.append("llm.call")
        return True

    outcome, run, retries, _checks, llm_calls = _run_through_worker(pipeline)

    assert outcome is DeliveryOutcome.ACK
    assert run.state == "failed"
    assert run.error_code == "pr_diff_too_large"
    assert retries.published == []
    assert llm_calls == []
    assert requested_paths == [
        f"{BB_PREFIX}/pullrequests/7",
        f"{BB_PREFIX}/diffstat/{BB_HEAD}..{BB_BASE}",
    ]


def test_bitbucket_oversized_patches_count_toward_20_mib_pr_diff_limit() -> None:
    """Bitbucket body_too_large omitted patches still count >1 MiB toward the 20 MiB L2 cap."""
    diff_requests: list[str] = []
    oversized_patch = b"x" * (1024 * 1024 + 1)

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"{BB_PREFIX}/pullrequests/7":
            return httpx.Response(200, json=bb_pr())
        if request.url.path == f"{BB_PREFIX}/diffstat/{BB_HEAD}..{BB_BASE}":
            return httpx.Response(
                200,
                json={
                    "size": 21,
                    "page": 1,
                    "pagelen": 100,
                    "values": [
                        {
                            "status": "added",
                            "lines_added": 1,
                            "lines_removed": 0,
                            "old": None,
                            "new": {"path": f"src/big_{i}.py", "size": 1024 * 1024 + 1},
                        }
                        for i in range(21)
                    ],
                },
            )
        if request.url.path == f"{BB_PREFIX}/diff/{BB_HEAD}..{BB_BASE}":
            diff_requests.append(request.url.params.get("path", ""))
            return httpx.Response(200, content=oversized_patch)
        raise AssertionError(request.url.path)

    async def pipeline(claimed: ClaimedAttempt, llm_calls: list[str]) -> bool:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
            vcs = HttpBitbucketVcsProvider(
                http=BitbucketRunHttp(client, BitbucketCredentials(), BB_TARGET),
                locator=bb_locator(),
            )
            await FetchVcsReviewInput(vcs, checkpoint=provider_checkpoint).execute(
                bb_locator(), BB_HEAD, BB_BASE
            )
        llm_calls.append("llm.call")
        return True

    outcome, run, retries, _checks, llm_calls = _run_through_worker(pipeline)

    assert outcome is DeliveryOutcome.ACK
    assert run.state == "failed"
    assert run.error_code == "pr_diff_too_large"
    assert retries.published == []
    assert llm_calls == []
    assert len(diff_requests) == 20


def test_gitlab_pr_diff_too_large_stops_before_head_file_calls() -> None:
    """GitLab diffs >100 000 cumulative lines fail with pr_diff_too_large before HEAD reads."""
    head_calls = 0

    async def pipeline(claimed: ClaimedAttempt, llm_calls: list[str]) -> bool:
        nonlocal head_calls
        router = GitLabRouter()
        router.canonical["changes_count"] = "11"
        ten_k_diff = "@@ -0,0 +1,10000 @@\n" + ("+x\n" * 10_000)

        def external(request: httpx.Request) -> httpx.Response:
            nonlocal head_calls
            if request.method == "HEAD":
                head_calls += 1
            if request.url.path.endswith("/versions/9"):
                data = gl_detail(router)
                data["real_size"] = "11"
                data["diffs"] = [
                    {
                        "old_path": f"src/f{i}.py",
                        "new_path": f"src/f{i}.py",
                        "new_file": True,
                        "deleted_file": False,
                        "renamed_file": False,
                        "diff": ten_k_diff,
                    }
                    for i in range(11)
                ]
                return gl_reply(data)
            return router.response(request)

        async with GitLabRunHttp(
            credentials=GitLabCredentials(),
            origin_policy=GL_POLICY,
            transport=httpx.MockTransport(external),
        ) as http:
            await FetchVcsReviewInput(
                HttpGitLabVcsProvider(http=http), checkpoint=gl_checkpoint
            ).execute(GL_INPUT.locator, GL_INPUT.head_sha, GL_INPUT.base_sha)
        llm_calls.append("llm.call")
        return True

    outcome, run, retries, _checks, llm_calls = _run_through_worker(pipeline)

    assert outcome is DeliveryOutcome.ACK
    assert run.state == "failed"
    assert run.error_code == "pr_diff_too_large"
    assert retries.published == []
    assert head_calls == 0
    assert llm_calls == []


def test_fetch_vcs_review_input_enforces_pr_diff_too_large_for_any_provider() -> None:
    """The provider-neutral ingestion wrapper also enforces MAX_PR_DIFF_LINES before blobs."""
    blob_calls: list[str] = []

    class _Provider:
        async def get_pull_request(
            self, locator: PullRequestLocator, *, checkpoint: Any
        ) -> VcsPullRequest:
            return VcsPullRequest(
                locator=locator,
                head_sha=_HEAD,
                base_sha=_BASE,
                meta=PullRequestMeta(
                    title="huge",
                    description=None,
                    author="octo",
                    source_branch="feat",
                    target_branch="main",
                    labels=(),
                    files_changed=2,
                    lines_added=MAX_PR_DIFF_LINES + 1,
                    lines_removed=0,
                    is_draft=False,
                    is_fork=False,
                ),
            )

        async def get_diff(
            self, pull_request: VcsPullRequest, *, checkpoint: Any
        ) -> tuple[VcsFile, ...]:
            return (
                VcsFile(
                    "a.py", "added", _BLOB, None, MAX_PR_DIFF_LINES, 0, MAX_PR_DIFF_LINES, None
                ),
                VcsFile("b.py", "added", _BLOB, None, 1, 0, 1, None),
            )

        async def get_blob(
            self, locator: PullRequestLocator, sha: str, *, checkpoint: Any
        ) -> bytes:
            blob_calls.append(sha)
            return b"x"

    with pytest.raises(RunFailure) as err:
        asyncio.run(
            FetchVcsReviewInput(_Provider(), checkpoint=provider_checkpoint).execute(
                PullRequestLocator(17, "octo/repo", 7), _HEAD, _BASE
            )
        )
    assert err.value.error_code == "pr_diff_too_large"
    assert blob_calls == []


def test_summary_only_threshold_between_3000_and_100000_uses_shared_constant() -> None:
    """QA-LIM-15 / QA-LIM-16a: 3000 stays reviewable, 3001..100000 triggers summary-only."""
    at_limit = [
        get_run_diff.DiffSnapshot(
            "src/a.py",
            patch="@@ -0,0 +1,1 @@\n+x\n",
            additions=MAX_DIFF_LINES,
            deletions=0,
            changes=MAX_DIFF_LINES,
        )
    ]
    over_limit = [
        get_run_diff.DiffSnapshot(
            "src/a.py",
            patch="@@ -0,0 +1,1 @@\n+x\n",
            additions=MAX_DIFF_LINES + 1,
            deletions=0,
            changes=MAX_DIFF_LINES + 1,
        )
    ]
    assert get_run_diff.over_max_diff_lines(at_limit, excluded=lambda _: False) is False
    assert get_run_diff.over_max_diff_lines(over_limit, excluded=lambda _: False) is True


@pytest.mark.parametrize(
    ("window_name", "below_cap", "at_cap"),
    [
        ("pr_5m", 2, 3),
        ("pr_1h", 9, 10),
        ("repo_1h", 29, 30),
        ("repo_24h", 99, 100),
        ("ws_1h", 119, 120),
        ("ws_24h", 499, 500),
    ],
)
def test_rate_limit_all_six_windows_boundary_and_overflow(
    window_name: str, below_cap: int, at_cap: int
) -> None:
    """QA-LIM-21/22: each of the 6 T5 windows allows Nth run and skips (N+1)th with 0 LLM."""
    boundary_counts = RateLimitWindowCounts(**{window_name: below_cap})
    overflow_counts = RateLimitWindowCounts(**{window_name: at_cap})
    assert rate_limit_exceeded(boundary_counts) is False
    assert rate_limit_exceeded(overflow_counts) is True

    async def pipeline(claimed: ClaimedAttempt, llm_calls: list[str]) -> bool:
        llm_calls.append("llm.call")
        return True

    # At boundary (N-1 already started): Nth run proceeds.
    ok_run = FakeRun(rate_limit_counts=boundary_counts)
    outcome, ok_run, _retries, _checks, ok_llm = _run_through_worker(pipeline, run=ok_run)
    assert outcome is DeliveryOutcome.ACK
    assert ok_run.state == "running"
    assert ok_run.rate_limit_checks == 1
    assert ok_llm == ["llm.call"]

    # Over boundary (N already started): (N+1)th run is skipped/rate_limited with 0 llm.call.
    skip_run = FakeRun(rate_limit_counts=overflow_counts)
    outcome, skip_run, retries, checks, skip_llm = _run_through_worker(pipeline, run=skip_run)
    assert outcome is DeliveryOutcome.ACK
    assert skip_run.state == "skipped"
    assert skip_run.error_code == "rate_limited"
    assert skip_run.rate_limit_checks == 1
    assert retries.published == []
    assert skip_llm == []
    assert len(checks.views) == 1
    view = checks.views[0]
    assert view.status == "completed"
    assert view.conclusion == "skipped"
    assert view.title == "AI-ревью пропущено"
    assert view.summary == (
        "Превышен лимит частоты запусков ревью. "
        "Требуется новый пуш в PR или ручной перезапуск из UI."
    )


def test_rate_limit_exempts_retries_and_reruns_and_runs_after_cheap_guards() -> None:
    """QA-LIM-23e & INC §7.3.1: retries (attempt>=1), reruns, and cheap-guard rejects skip lock."""
    saturated = RateLimitWindowCounts(
        pr_5m=3,
        pr_1h=10,
        repo_1h=30,
        repo_24h=100,
        ws_1h=120,
        ws_24h=500,
    )

    async def pipeline(claimed: ClaimedAttempt, llm_calls: list[str]) -> bool:
        llm_calls.append("llm.call")
        return True

    # 1. Retry attempt >= 1 bypasses rate-limit windows entirely.
    retry_run = FakeRun(attempt=1, rate_limit_counts=saturated)
    _, retry_run, _, _, retry_llm = _run_through_worker(pipeline, run=retry_run)
    assert retry_run.state == "running"
    assert retry_run.rate_limit_checks == 0
    assert retry_llm == ["llm.call"]

    # 2. Manual rerun (trigger='rerun') bypasses T5 windows (it uses its own API quota).
    rerun = FakeRun(trigger="rerun", rate_limit_counts=saturated)
    _, rerun, _, _, rerun_llm = _run_through_worker(pipeline, run=rerun)
    assert rerun.state == "running"
    assert rerun.rate_limit_checks == 0
    assert rerun_llm == ["llm.call"]

    # 3. Manual trigger ('manual') IS subject to T5 windows.
    manual = FakeRun(trigger="manual", rate_limit_counts=saturated)
    _, manual, _, _, manual_llm = _run_through_worker(pipeline, run=manual)
    assert manual.state == "skipped"
    assert manual.error_code == "rate_limited"
    assert manual.rate_limit_checks == 1
    assert manual_llm == []

    # 4. Cheap guards run BEFORE rate-limit lock/query (budget_paused, rule_not_matched, etc.).
    budget_run = FakeRun(
        daily_budget_usd=Decimal("1.00"),
        spent_today_usd=Decimal("0.60"),
        rate_limit_counts=saturated,
    )
    _, budget_run, _, _, budget_llm = _run_through_worker(pipeline, run=budget_run)
    assert budget_run.state == "skipped"
    assert budget_run.error_code == "budget_paused"
    assert budget_run.rate_limit_checks == 0
    assert budget_llm == []

    branch_run = FakeRun(rate_limit_counts=saturated)
    _, branch_run, _, _, branch_llm = _run_through_worker(
        pipeline, run=branch_run, selection_matches=False
    )
    assert branch_run.state == "skipped"
    assert branch_run.error_code == "rule_not_matched"
    assert branch_run.rate_limit_checks == 0
    assert branch_llm == []

    disabled_run = FakeRun(repository_enabled=False, rate_limit_counts=saturated)
    _, disabled_run, _, _, disabled_llm = _run_through_worker(pipeline, run=disabled_run)
    assert disabled_run.state == "skipped"
    assert disabled_run.error_code == "repo_disabled"
    assert disabled_run.rate_limit_checks == 0
    assert disabled_llm == []


def test_pr_limit_codes_render_expected_check_runs_and_match_specs() -> None:
    """AC4: PIPELINE_SPEC §6/§6.2 and CVS §2.2 document all PR limit codes as active."""
    target = CheckRunTarget(17, "octo/repo", _HEAD, RUN)
    for code in ("too_many_files", "pr_diff_too_large"):
        view = check_run_view(CheckRunReport(target, "failed", 1, error_code=code))
        assert view.status == "completed"
        assert view.conclusion == "neutral"
        assert view.summary.startswith(f"`{code}`: ")
    rate_view = check_run_view(CheckRunReport(target, "skipped", 0, error_code="rate_limited"))
    assert rate_view.status == "completed"
    assert rate_view.conclusion == "skipped"
    assert rate_view.title == "AI-ревью пропущено"
    assert "`rate_limited`" not in rate_view.summary

    pipeline_spec = (ROOT / "docs/PIPELINE_SPEC.md").read_text(encoding="utf-8")
    section6 = pipeline_spec.split("## 6. Каталог `error_code`", 1)[1].split("### 6.1", 1)[0]
    for code in ("rate_limited", "too_many_files", "pr_diff_too_large"):
        assert f"| `{code}` |" in section6
        assert f"`{code}` — **цель #306 Ч.3" not in section6

    cvs = (ROOT / "docs/CONTEXT_AND_VERIFICATION_SPEC.md").read_text(encoding="utf-8")
    section2_2 = cvs.split("**Каноническая классификация и исходы.**", 1)[1].split("## 3.", 1)[0]
    for token in ("too_many_files", "pr_diff_too_large", "rate_limited", "100 000", "20 MiB"):
        assert token in section2_2
