"""Worker handling of one ``review.run/v1`` delivery: RunGuard, claim and attempt (T4-T11)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID

from app.common.application.title_keywords import match_title_keyword
from app.common.application.unit_of_work import UnitOfWork
from app.modules.reviews.application.bitbucket_status import (
    BitbucketStatusGateway,
    update_bitbucket_status,
)
from app.modules.reviews.application.check_runs import (
    CheckRunGateway,
    CheckRunReport,
    check_run_view,
)
from app.modules.reviews.application.conventions import (
    ConventionsModel,
    ConventionsRequest,
    RepositoryConventionsSource,
    RepositoryFile,
    RepositorySnapshot,
    RepositoryTreeInput,
)
from app.modules.reviews.application.daily_budget import daily_budget_paused
from app.modules.reviews.application.execute_review import ReviewModel, ReviewReply
from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.gitlab_skip_notes import (
    GitLabSkipNoteGateway,
    notify_gitlab_skip_note,
)
from app.modules.reviews.application.llm import EngineName
from app.modules.reviews.application.pr_limits import (
    RateLimitWindowCounts,
    is_rate_limited_trigger,
    rate_limit_exceeded,
)
from app.modules.reviews.application.process_run import RunDiffProvider
from app.modules.reviews.application.prompt_builder import PullRequestMeta, ReviewContext
from app.modules.reviews.application.queue_messages import RunRetryQueue
from app.modules.reviews.application.review_output import PublishedFinding, ReviewProvider
from app.modules.reviews.application.run_failures import (
    FAST_ATTEMPT_DEADLINE,
    HEARTBEAT_INTERVAL,
    LEASE,
    MAX_ATTEMPTS,
    RETRYABLE_ERROR_CODES,
    RetryDelays,
    RunCancelled,
    RunFailure,
    RunSkipped,
    cancellation_reason,
    classify_failure,
)
from app.modules.reviews.application.run_trigger import RunTrigger
from app.modules.reviews.application.try_enqueue_webhook_run import PendingRunMessage

_LOGGER = logging.getLogger(__name__)
_PIPELINE_CANCEL_WAIT = 5.0

TERMINAL_STATES = frozenset({"succeeded", "failed", "cancelled", "skipped"})


class DeliveryOutcome(StrEnum):
    ACK = "ack"
    DEAD_LETTER = "dead_letter"


@dataclass(frozen=True)
class RunGuardSnapshot:
    """PostgreSQL state RunGuard decides on, read under the Run row lock."""

    run_id: UUID
    workspace_id: UUID
    state: str
    attempt: int
    available_at: datetime
    cancel_requested: bool
    head_sha: str
    pr_head_sha: str
    pr_open: bool
    repository_enabled: bool
    daily_budget_usd: Decimal
    spent_today_usd: Decimal
    engine: EngineName
    prompt_version_id: UUID
    rule_version_id: UUID
    origin_active: bool = True
    repository_id: UUID | None = None
    code_change_id: UUID | None = None
    trigger: RunTrigger = "webhook"
    provider: str = "github"
    pr_title: str = ""
    ai_review_labeled: bool = False
    skip_title_keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class ClaimedAttempt:
    """What the pipeline and the LLM gateway (#33) know about the running attempt."""

    run_id: UUID
    workspace_id: UUID
    attempt: int
    engine: EngineName
    deadline: datetime
    prompt_version_id: UUID
    rule_version_id: UUID
    worker_id: str
    repository_id: UUID | None = None


class CheckRunReports(Protocol):
    async def provider_origin_active(self, run_id: UUID) -> bool: ...

    async def check_run_report(self, run_id: UUID) -> CheckRunReport | None: ...


class CheckRunReportUnitOfWork(UnitOfWork, Protocol):
    @property
    def runs(self) -> CheckRunReports: ...


class RunLifecycleStore(CheckRunReports, Protocol):
    async def lock_for_claim(self, run_id: UUID) -> RunGuardSnapshot | None: ...

    async def count_rate_limit_windows(
        self,
        *,
        run_id: UUID,
        workspace_id: UUID,
        repository_id: UUID | None,
        code_change_id: UUID | None,
        now: datetime,
    ) -> RateLimitWindowCounts: ...

    async def claim(
        self, run_id: UUID, *, worker_id: str, now: datetime, lease_until: datetime
    ) -> int: ...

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
    ) -> bool: ...

    async def extend_lease(self, run_id: UUID, worker_id: str, lease_until: datetime) -> bool: ...

    async def requeue(self, run_id: UUID, *, worker_id: str | None, available_at: datetime) -> bool:
        """``running`` → ``queued`` with ``lease_until = null`` (T9, T12)."""
        ...

    async def cancellation_reason(self, run_id: UUID) -> str | None: ...

    async def run_message(self, run_id: UUID) -> PendingRunMessage | None: ...


class RunLifecycleUnitOfWork(UnitOfWork, Protocol):
    @property
    def runs(self) -> RunLifecycleStore: ...


class RunSelectionRule(Protocol):
    """Repository PR selection rule (T5 ``rule_not_matched``)."""

    async def matches(self, run_id: UUID) -> bool: ...


class MatchAllRuns:
    """Without a selection rule every PR passes; the worker wires the repository branch filter."""

    async def matches(self, run_id: UUID) -> bool:
        return True


type ReviewPipeline = Callable[[ClaimedAttempt], Coroutine[Any, Any, bool]]


@dataclass
class _Execution:
    claim_candidate: bool = False
    pipeline: asyncio.Future[bool] | None = None


class _LeaseLost(Exception):
    pass


class _DeadlineReached(Exception):
    pass


class AttemptCheckpoint:
    """Checkpoint before each LLM call: attempt deadline and ``cancel_requested`` (§3, T11)."""

    def __init__(
        self,
        uow_factory: Callable[[], RunLifecycleUnitOfWork],
        run_id: UUID,
        deadline: datetime,
        now: Callable[[], datetime],
    ) -> None:
        self._uow_factory = uow_factory
        self._run_id = run_id
        self._deadline = deadline
        self._now = now

    async def __call__(self) -> None:
        if self._now() >= self._deadline:
            raise RunFailure("deadline_exceeded", "attempt deadline passed on a checkpoint")
        async with self._uow_factory() as uow:
            reason = await uow.runs.cancellation_reason(self._run_id)
        if reason is not None:
            raise RunCancelled(reason)


class AttemptProvider(
    RunDiffProvider,
    RepositoryConventionsSource,
    ConventionsModel,
    ReviewModel,
    ReviewProvider,
    Protocol,
):
    """Every provider call one review attempt makes."""


class CheckpointedProvider:
    """Run the attempt checkpoint before every LLM call of the pipeline (§3, T11)."""

    def __init__(self, inner: AttemptProvider, checkpoint: Callable[[], Awaitable[None]]) -> None:
        self._inner = inner
        self._checkpoint = checkpoint

    async def fetch_diff(self, *, code_change_id: UUID, head_sha: str) -> list[DiffSnapshot]:
        return await self._inner.fetch_diff(code_change_id=code_change_id, head_sha=head_sha)

    async def fetch_file_content(self, *, code_change_id: UUID, head_sha: str, path: str) -> str:
        return await self._inner.fetch_file_content(
            code_change_id=code_change_id, head_sha=head_sha, path=path
        )

    async def fetch_agents_md(self, repository_id: UUID) -> RepositorySnapshot:
        return await self._inner.fetch_agents_md(repository_id)

    async def fetch_tree(self, repository_id: UUID) -> RepositoryTreeInput:
        return await self._inner.fetch_tree(repository_id)

    async def fetch_files(
        self, repository_id: UUID, paths: tuple[str, ...]
    ) -> tuple[RepositoryFile, ...]:
        return await self._inner.fetch_files(repository_id, paths)

    async def draft_conventions(self, *, request: ConventionsRequest) -> Mapping[str, object]:
        await self._checkpoint()
        return await self._inner.draft_conventions(request=request)

    async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta | None:
        return await self._inner.get_pull_request_meta(run_id)

    async def draft_review(
        self, *, context: ReviewContext
    ) -> Mapping[str, object] | str | bytes | ReviewReply:
        await self._checkpoint()
        return await self._inner.draft_review(context=context)

    async def publish_review(
        self,
        *,
        commit_sha: str,
        body: str,
        findings: tuple[PublishedFinding, ...],
        idempotency_key: str,
    ) -> None:
        await self._inner.publish_review(
            commit_sha=commit_sha, body=body, findings=findings, idempotency_key=idempotency_key
        )


@dataclass(frozen=True)
class ProviderStatusNotifiers:
    """Optional provider-side status and skip-note notifiers for a worker."""

    bitbucket_statuses: BitbucketStatusGateway | None = None
    gitlab_skip_notes: GitLabSkipNoteGateway | None = None


class HandleReviewRun:
    def __init__(
        self,
        *,
        uow_factory: Callable[[], RunLifecycleUnitOfWork],
        pipeline: ReviewPipeline,
        retry_queue: RunRetryQueue,
        check_runs: CheckRunGateway | None,
        worker_id: str,
        provider_notifiers: ProviderStatusNotifiers | None = None,
        selection: RunSelectionRule | None = None,
        delays: RetryDelays | None = None,
        attempt_deadline: timedelta = FAST_ATTEMPT_DEADLINE,
        heartbeat_interval: timedelta = HEARTBEAT_INTERVAL,
        lease: timedelta = LEASE,
        run_url: Callable[[UUID], str | None] = lambda _: None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        notifiers = provider_notifiers or ProviderStatusNotifiers()
        self._uow_factory = uow_factory
        self._pipeline = pipeline
        self._pipelines: set[asyncio.Future[bool]] = set()
        self._retry_queue = retry_queue
        self._check_runs = check_runs
        self._bitbucket_statuses = notifiers.bitbucket_statuses
        self._gitlab_skip_notes = notifiers.gitlab_skip_notes
        self._worker_id = worker_id
        self._selection = selection or MatchAllRuns()
        self._delays = delays or RetryDelays()
        self._attempt_deadline = attempt_deadline
        self._heartbeat = heartbeat_interval.total_seconds()
        self._lease = lease
        self._run_url = run_url
        self._now = now

    async def wait_for_quiescence(self) -> None:
        """Join this handler's pipelines after the worker has stopped all deliveries.

        Normal watchdog outcomes stay immediate even if a cancelled phase resists.
        Shutdown joins those owned futures before closing their database/provider pools.
        """
        if self._pipelines:
            _LOGGER.warning("Worker joining %s still-active review pipelines", len(self._pipelines))
        while self._pipelines:
            await asyncio.wait(self._pipelines.copy())

    async def execute(self, run_id: UUID) -> DeliveryOutcome:
        execution = _Execution()
        try:
            return await self._execute(run_id, execution)
        except asyncio.CancelledError:
            if execution.claim_candidate:
                cleanup = asyncio.create_task(self._expire_interrupted_lease(run_id, execution))
                # Retain cleanup through repeated caller cancellation; the worker supervisor
                # owns the process-wide cleanup budget and keeps DB resources available.
                while not cleanup.done():
                    try:
                        await asyncio.shield(cleanup)
                    except asyncio.CancelledError:
                        continue
                cleanup.result()
            raise

    async def _expire_interrupted_lease(self, run_id: UUID, execution: _Execution) -> None:
        if execution.pipeline is not None and not execution.pipeline.done():
            _LOGGER.warning(
                "Run %s pipeline is still active; interrupted lease retained until quiescence",
                run_id,
            )
            # Keep the consumer (and its worker resources) owned until writes stop.
            # Observe without a second cancellation; the process deadline bounds a
            # pipeline that never cooperates, while its existing lease remains intact.
            await asyncio.wait({execution.pipeline})
        try:
            async with self._uow_factory() as uow:
                snapshot = await uow.runs.lock_for_claim(run_id)
                if snapshot is None or snapshot.state != "running":
                    return
                # lock_for_claim holds the Run row lock through commit: publication cannot
                # race this running-only check. extend_lease independently fences worker_id.
                expired = await uow.runs.extend_lease(
                    run_id, self._worker_id, self._now() - timedelta(microseconds=1)
                )
                if expired:
                    await uow.commit()
        except Exception:
            _LOGGER.exception("Run %s interrupted lease cleanup failed", run_id)

    async def _evaluate_queued_decision(
        self,
        uow: RunLifecycleUnitOfWork,
        snapshot: RunGuardSnapshot,
        matches: bool,
        now: datetime,
    ) -> tuple[str, str, str | None] | None:
        decision = self._guard(snapshot, matches)
        if decision is None and snapshot.attempt == 0 and is_rate_limited_trigger(snapshot.trigger):
            counts = await uow.runs.count_rate_limit_windows(
                run_id=snapshot.run_id,
                workspace_id=snapshot.workspace_id,
                repository_id=snapshot.repository_id,
                code_change_id=snapshot.code_change_id,
                now=now,
            )
            if rate_limit_exceeded(counts):
                return ("skipped", "rate_limited", None)
        return decision

    async def _notify_without_claim(
        self, run_id: UUID, state: str, reason: str, attempt: int
    ) -> None:
        # No check-run before the first claim, except an immediate T5 skip (§7).
        if reason == "closed" or (
            reason != "repo_disabled" and (state == "skipped" or attempt >= 1)
        ):
            await self._update_check_run(run_id)
            if reason == "title_keyword_matched":
                await notify_gitlab_skip_note(self._gitlab_skip_notes, run_id)
        elif self._bitbucket_statuses is not None:
            await update_bitbucket_status(self._bitbucket_statuses, run_id, self._run_url(run_id))

    async def _execute(self, run_id: UUID, execution: _Execution) -> DeliveryOutcome:
        matches = await self._selection.matches(run_id)
        async with self._uow_factory() as uow:
            snapshot = await uow.runs.lock_for_claim(run_id)
            now = self._now()
            if snapshot is None:
                return DeliveryOutcome.ACK
            if snapshot.state in TERMINAL_STATES and snapshot.attempt >= 1:
                # RunGuard closes the check-run of a Run finished without a worker (T6, T13).
                decision: tuple[str, str, str | None] | None = (snapshot.state, "closed", None)
            elif snapshot.state != "queued" or snapshot.available_at > now:
                return DeliveryOutcome.ACK
            else:
                decision = await self._evaluate_queued_decision(uow, snapshot, matches, now)
                if decision is not None:
                    state, reason, error_message = decision
                    await uow.runs.finish(
                        run_id,
                        from_state="queued",
                        worker_id=None,
                        state=state,
                        error_code=reason,
                        error_message=error_message,
                        now=now,
                    )
                else:
                    # Keep this candidate set through the whole delivery, including the
                    # committed pipeline. Cancellation waits for pipeline quiescence, then
                    # checks persisted claim state and ownership in a fresh locked transaction.
                    execution.claim_candidate = True
                    attempt = await uow.runs.claim(
                        run_id, worker_id=self._worker_id, now=now, lease_until=now + self._lease
                    )
                await uow.commit()

        if decision is not None:
            await self._notify_without_claim(run_id, decision[0], decision[1], snapshot.attempt)
            return DeliveryOutcome.ACK

        await self._update_check_run(run_id)
        return await self._run_attempt(
            ClaimedAttempt(
                run_id=run_id,
                workspace_id=snapshot.workspace_id,
                attempt=attempt,
                engine=snapshot.engine,
                deadline=now + self._attempt_deadline,
                prompt_version_id=snapshot.prompt_version_id,
                rule_version_id=snapshot.rule_version_id,
                worker_id=self._worker_id,
                repository_id=snapshot.repository_id,
            ),
            execution,
        )

    @staticmethod
    def _guard(snapshot: RunGuardSnapshot, matches: bool) -> tuple[str, str, str | None] | None:
        if not snapshot.origin_active:
            return "cancelled", "installation_unavailable", None
        reason = cancellation_reason(
            pr_open=snapshot.pr_open,
            head_current=snapshot.head_sha == snapshot.pr_head_sha,
            cancel_requested=snapshot.cancel_requested,
        )
        if reason is not None:
            return "cancelled", reason, None
        if not snapshot.repository_enabled:
            return "skipped", "repo_disabled", None
        if not matches:
            return "skipped", "rule_not_matched", None
        if (
            snapshot.trigger == "webhook"
            and snapshot.attempt == 0
            and not (snapshot.provider == "github" and snapshot.ai_review_labeled)
        ):
            matched_keyword = match_title_keyword(snapshot.pr_title, snapshot.skip_title_keywords)
            if matched_keyword is not None:
                return "skipped", "title_keyword_matched", matched_keyword
        if daily_budget_paused(snapshot.daily_budget_usd, snapshot.spent_today_usd):
            return "skipped", "budget_paused", None
        return None

    async def _run_attempt(self, claimed: ClaimedAttempt, execution: _Execution) -> DeliveryOutcome:
        try:
            if await self._watch(claimed, execution):
                return DeliveryOutcome.ACK
            reason = await self._cancellation_reason(claimed.run_id)
            if reason is not None:
                return await self._cancel(claimed, reason)
            failure = RunFailure("internal_error", "the review pipeline produced no result")
        except _LeaseLost:
            _LOGGER.warning("Run %s lease was taken over; the attempt stops", claimed.run_id)
            return DeliveryOutcome.ACK
        except RunCancelled as cancelled:
            reason = await self._cancellation_reason(claimed.run_id)
            return await self._cancel(claimed, reason or str(cancelled))
        except RunSkipped as skipped:
            if await self._finish_running(claimed, "skipped", skipped.reason, None):
                await self._update_check_run(claimed.run_id)
            return DeliveryOutcome.ACK
        except _DeadlineReached:
            failure = RunFailure("deadline_exceeded", "the attempt watchdog stopped the run")
            _LOGGER.error(
                "Run %s attempt failed: %s",
                claimed.run_id,
                failure.error_code,
                extra={"run_id": str(claimed.run_id), "error_type": failure.error_code},
            )
        except Exception as exc:
            failure = classify_failure(exc)
            # Error tracking: the trace of the run gets the exception (docs/MONITORING.md §11).
            _LOGGER.error(
                "Run %s attempt failed: %s",
                claimed.run_id,
                failure.error_code,
                exc_info=exc,
                extra={"run_id": str(claimed.run_id)},
            )
        return await self._fail(claimed, failure)

    async def _watch(self, claimed: ClaimedAttempt, execution: _Execution) -> bool:
        """Run the pipeline under the attempt watchdog, renewing the lease until the deadline."""
        task = asyncio.ensure_future(self._pipeline(claimed))
        self._pipelines.add(task)
        task.add_done_callback(self._pipelines.discard)
        execution.pipeline = task

        def retrieve_result(completed: asyncio.Future[bool]) -> None:
            if not completed.cancelled() and (error := completed.exception()) is not None:
                _LOGGER.error(
                    "Run %s cancelled pipeline failed during cleanup",
                    claimed.run_id,
                    exc_info=(type(error), error, error.__traceback__),
                )

        try:
            while True:
                remaining = (claimed.deadline - self._now()).total_seconds()
                if remaining <= 0:
                    raise _DeadlineReached
                done, _ = await asyncio.wait({task}, timeout=min(self._heartbeat, remaining))
                if task in done:
                    return task.result()
                now = self._now()
                if now >= claimed.deadline:
                    # Heartbeat is sent only before the attempt deadline (T7).
                    raise _DeadlineReached
                async with self._uow_factory() as uow:
                    extended = await uow.runs.extend_lease(
                        claimed.run_id, claimed.worker_id, now + self._lease
                    )
                    await uow.commit()
                if not extended:
                    raise _LeaseLost
        except asyncio.CancelledError:
            # The child can finish just before caller cancellation wins asyncio.wait.
            # Retrieve that result too; the normal attempt classifier never sees it.
            if task.done():
                retrieve_result(task)
            raise
        finally:
            if not task.done():
                task.add_done_callback(retrieve_result)
                task.cancel()
                # A phase that ignores cancellation is left to lease expiry (T12, T13).
                await asyncio.wait({task}, timeout=_PIPELINE_CANCEL_WAIT)

    async def _cancellation_reason(self, run_id: UUID) -> str | None:
        async with self._uow_factory() as uow:
            return await uow.runs.cancellation_reason(run_id)

    async def _cancel(self, claimed: ClaimedAttempt, reason: str) -> DeliveryOutcome:
        if await self._finish_running(claimed, "cancelled", reason, None):
            await self._update_check_run(claimed.run_id)
        return DeliveryOutcome.ACK

    async def _fail(self, claimed: ClaimedAttempt, failure: RunFailure) -> DeliveryOutcome:
        reason = await self._cancellation_reason(claimed.run_id)
        if reason == "installation_unavailable":
            return await self._cancel(claimed, reason)
        retryable = failure.error_code in RETRYABLE_ERROR_CODES
        if retryable and claimed.attempt < MAX_ATTEMPTS:
            key, delay = self._delays.for_failure(claimed.attempt, failure)
            async with self._uow_factory() as uow:
                requeued = await uow.runs.requeue(
                    claimed.run_id,
                    worker_id=claimed.worker_id,
                    available_at=self._now() + delay,
                )
                message = await uow.runs.run_message(claimed.run_id)
                await uow.commit()
            if requeued and message is not None:
                _LOGGER.warning(
                    "Run %s attempt %s failed with %s (%s); retry in %s via the %s queue",
                    claimed.run_id,
                    claimed.attempt,
                    failure.error_code,
                    failure.message,
                    delay,
                    key,
                )
                # A failed confirm propagates: redelivery is acked by RunGuard, T18 republishes.
                await self._retry_queue.publish_retry(message, key)
            return DeliveryOutcome.ACK
        if not await self._finish_running(
            claimed, "failed", failure.error_code, failure.message[:2000]
        ):
            return DeliveryOutcome.ACK
        await self._update_check_run(claimed.run_id)
        if await self._cancellation_reason(claimed.run_id) == "installation_unavailable":
            return DeliveryOutcome.ACK
        return DeliveryOutcome.DEAD_LETTER if retryable else DeliveryOutcome.ACK

    async def _finish_running(
        self, claimed: ClaimedAttempt, state: str, error_code: str, error_message: str | None
    ) -> bool:
        async with self._uow_factory() as uow:
            finished = await uow.runs.finish(
                claimed.run_id,
                from_state="running",
                worker_id=claimed.worker_id,
                state=state,
                error_code=error_code,
                error_message=error_message,
                now=self._now(),
            )
            await uow.commit()
        return finished

    async def _update_check_run(self, run_id: UUID) -> None:
        await update_check_run(self._uow_factory, self._check_runs, run_id, self._run_url)
        if self._bitbucket_statuses is not None:
            await update_bitbucket_status(self._bitbucket_statuses, run_id, self._run_url(run_id))


async def update_check_run(
    uow_factory: Callable[[], CheckRunReportUnitOfWork],
    gateway: CheckRunGateway | None,
    run_id: UUID,
    run_url: Callable[[UUID], str | None],
) -> None:
    """Show the current Run state on its check-run; a GitHub error never changes the Run (§5.2)."""
    if gateway is None:
        return
    async with uow_factory() as uow:
        report = await uow.runs.check_run_report(run_id)
    if report is None or report.provider != "github":
        return
    report = replace(report, run_url=run_url(run_id))

    async def checkpoint() -> None:
        async with uow_factory() as uow:
            active = await uow.runs.provider_origin_active(run_id)
        if not active:
            raise RunCancelled("installation_unavailable")

    try:
        await gateway.upsert(report.target, check_run_view(report), checkpoint=checkpoint)
    except RunCancelled as cancelled:
        _LOGGER.info("Check-run update cancelled for run %s: %s", run_id, cancelled)
        return
    except Exception:
        _LOGGER.exception("Check-run update failed for run %s", run_id)
