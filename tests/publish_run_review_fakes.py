"""Shared fakes and runner for ``PublishRunReview`` tests (#298)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from types import TracebackType
from typing import Any, Self
from uuid import UUID

from app.modules.reviews.application.check_runs import (
    CheckRunReport,
    CheckRunTarget,
    CheckRunView,
    RunProviderCheckpoint,
)
from app.modules.reviews.application.publish_run_review import (
    PublishContext,
    PublishError,
    PublishRunReview,
    PullRequestReviewGateway,
    ReviewSubmission,
    SubmittedReview,
)
from app.modules.reviews.application.queue_messages import ReviewPublishPointer
from app.modules.reviews.application.review_output import PublishedFinding

RUN = UUID("11111111-1111-1111-1111-111111111111")
FINDING_ID = UUID("22222222-2222-2222-2222-222222222222")
OTHER_FINDING_ID = UUID("33333333-3333-3333-3333-333333333333")
NOW = datetime(2026, 9, 30, 12, 0, tzinfo=UTC)
HEAD = "a" * 40
HASH = "f" * 64
FINDING = PublishedFinding(
    path="src/app.py",
    line=3,
    start_line=None,
    severity="high",
    category="correctness",
    title="Wrong branch",
    body="The branch is inverted.",
    suggestion=None,
    confidence=0.9,
    rule_name=None,
    finding_id=FINDING_ID,
)
POINTER = ReviewPublishPointer(RUN, HEAD, HASH, "COMMENT")
PROJECT_ID = 5150
STORED_BODY = "\n".join(
    [
        "## Review summary",
        "",
        "**Verdict:** blocking",
        "**Risk summary:** critical: 0, high: 1, medium: 0, low: 0, info: 0",
        "**Checked files:**",
        "- src/app.py",
        "",
        "**Main issue:** inverted branch",
    ]
)


def context(**change: Any) -> PublishContext:
    """Build a ``PublishContext`` fixture with GitHub defaults."""
    base = PublishContext(
        run_id=RUN,
        state="publishing",
        cancel_requested=False,
        head_sha=HEAD,
        pr_head_sha=HEAD,
        pr_open=True,
        origin_active=True,
        installation_id=17,
        repository_full_name="octo/repo",
        pr_number=7,
        review_body="## Review summary",
        findings=(FINDING,),
        findings_hash=HASH,
        provider="github",
        project_id=101,
    )
    return replace(base, **change)


def gitlab_context(**change: Any) -> PublishContext:
    """Build a ``PublishContext`` fixture configured for GitLab."""
    return context(provider="gitlab", project_id=PROJECT_ID, **change)


def _inline_placement_keys(ctx: PublishContext) -> dict[UUID, bool]:
    return {item.finding_id: True for item in ctx.findings if item.finding_id is not None}


@dataclass
class Store:
    """In-memory lifecycle store fake for ``PublishRunReview`` unit tests."""

    context: PublishContext
    state: str = "publishing"
    error_code: str | None = None
    error_message: str | None = None
    open_units: int = 0
    fail_complete_once: bool = False
    completed: list[tuple[int, tuple[int, ...], tuple[UUID, ...]]] = field(default_factory=list)
    inline_placement: dict[UUID, bool] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.inline_placement:
            self.inline_placement = _inline_placement_keys(self.context)

    async def publish_context(self, run_id: UUID) -> PublishContext | None:
        return replace(self.context, state=self.state)

    async def complete_publication(
        self,
        run_id: UUID,
        *,
        review_id: int,
        comment_ids: tuple[int, ...],
        findings_hash: str,
        moved_to_body_finding_ids: tuple[UUID, ...] = (),
        now: datetime,
        expected_publication: PublishContext | None = None,
    ) -> str | None:
        if self.fail_complete_once:
            self.fail_complete_once = False
            raise RuntimeError("simulated crash before publication commit")
        assert findings_hash == HASH
        for key in moved_to_body_finding_ids:
            if key in self.inline_placement:
                self.inline_placement[key] = False
        self.completed.append((review_id, comment_ids, moved_to_body_finding_ids))
        self.state = "succeeded"
        return self.state

    async def finish(
        self,
        run_id: UUID,
        *,
        from_state: str,
        worker_id: str | None,
        state: str,
        error_code: str | None,
        error_message: str | None,
        now: datetime,
        expected_publication: PublishContext | None = None,
    ) -> bool:
        assert from_state == "publishing"
        self.state, self.error_code, self.error_message = state, error_code, error_message
        return True

    async def provider_origin_active(self, run_id: UUID) -> bool:
        return True

    async def check_run_report(self, run_id: UUID) -> CheckRunReport | None:
        inline = sum(1 for placed in self.inline_placement.values() if placed)
        body = len(self.inline_placement) - inline
        return CheckRunReport(
            CheckRunTarget(17, "octo/repo", HEAD, RUN),
            self.state,
            1,
            self.error_code,
            verdict="blocking",
            inline_count=inline,
            body_count=body,
        )


class Uow:
    """In-memory unit of work tracking open session depth around ``Store``."""

    def __init__(self, store: Store) -> None:
        self.runs = store
        self._store = store

    async def __aenter__(self) -> Self:
        self._store.open_units += 1
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._store.open_units -= 1
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


@dataclass
class Trace:
    """In-memory ``RunTrace`` fake."""

    records: list[tuple[str, dict[str, Any], Any]] = field(default_factory=list)

    async def record(
        self,
        run_id: UUID,
        tool: str,
        request: dict[str, Any],
        response: Any,
        started_at: datetime,
        duration_ms: int,
    ) -> None:
        assert duration_ms >= 0
        self.records.append((tool, request, response))


@dataclass
class Reviews:
    """In-memory GitHub review gateway fake."""

    results: list[SubmittedReview | PublishError]
    submissions: list[ReviewSubmission] = field(default_factory=list)

    async def submit_review(
        self, submission: ReviewSubmission, *, checkpoint: RunProviderCheckpoint
    ) -> SubmittedReview:
        await checkpoint()
        self.submissions.append(submission)
        result = self.results.pop(0)
        if isinstance(result, PublishError):
            raise result
        return result


@dataclass
class CheckRuns:
    """In-memory check-run gateway fake."""

    views: list[CheckRunView] = field(default_factory=list)

    async def upsert(
        self, target: CheckRunTarget, view: CheckRunView, *, checkpoint: RunProviderCheckpoint
    ) -> None:
        await checkpoint()
        self.views.append(view)


@dataclass
class GitLabReviews:
    """Fake GitLab discussions gateway. Records posts and refuses work inside a unit of work."""

    results: list[SubmittedReview | PublishError]
    store: Store
    calls: list[tuple[ReviewSubmission, int]] = field(default_factory=list)
    inlines: list[tuple[str, int]] = field(default_factory=list)
    summaries: list[str] = field(default_factory=list)

    async def submit_review(
        self, submission: ReviewSubmission, *, project_id: int
    ) -> SubmittedReview:
        assert self.store.open_units == 0
        self.calls.append((submission, project_id))
        result = self.results.pop(0)
        if isinstance(result, PublishError):
            raise result
        for finding in submission.findings:
            self.inlines.append((finding.path, finding.line))
        self.summaries.append(submission.body)
        return result


class DescriptionBadges:
    """Records the runs offered a description badge, and can fail after the review is stored."""

    def __init__(self, error: Exception | None = None) -> None:
        self.runs: list[UUID] = []
        self.error = error

    async def execute(self, run_id: UUID) -> None:
        self.runs.append(run_id)
        if self.error is not None:
            raise self.error


def run(
    store: Store,
    reviews: PullRequestReviewGateway | None,
    sleeps: list[float] | None = None,
    gitlab: GitLabReviews | None = None,
    pointer: ReviewPublishPointer = POINTER,
    badges: DescriptionBadges | None = None,
) -> tuple[Trace, CheckRuns]:
    """Run ``PublishRunReview`` synchronously against the shared fakes."""
    trace, check_runs = Trace(), CheckRuns()
    pauses = sleeps if sleeps is not None else []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)

    publisher_kwargs: dict[str, Any] = {}
    if gitlab is not None:
        publisher_kwargs["gitlab_reviews"] = gitlab
    if badges is not None:
        publisher_kwargs["pr_badges"] = badges

    asyncio.run(
        PublishRunReview(
            uow_factory=lambda: Uow(store),
            reviews=reviews,
            check_runs=check_runs,
            trace=trace,
            sleep=sleep,
            now=lambda: NOW,
            **publisher_kwargs,
        ).execute(pointer)
    )
    return trace, check_runs
