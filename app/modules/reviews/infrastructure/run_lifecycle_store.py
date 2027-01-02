"""PostgreSQL state transitions of the worker, publisher and reconciler (T4-T18)."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import ColumnElement, Select, and_, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.infrastructure.db.enums import CodeChangeState, Engine, RunState
from app.common.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.modules.analytics.infrastructure.models import UsageEvent
from app.modules.integrations.bitbucket.infrastructure.models import BitbucketRunOrigin
from app.modules.integrations.gitlab.infrastructure.request_credentials import (
    active_gitlab_target_metadata,
)
from app.modules.repositories.infrastructure.models import ProviderInstallation, Repository
from app.modules.reviews.application.check_runs import (
    CheckRunReport,
    CheckRunTarget,
    is_summary_only_stop,
    summary_only_reason_of,
)
from app.modules.reviews.application.diff_map import VcsProviderName
from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.handle_review_run import RunGuardSnapshot
from app.modules.reviews.application.policy_errors import policy_error_detail
from app.modules.reviews.application.pr_limits import (
    RATE_LIMIT_WINDOW_1H,
    RATE_LIMIT_WINDOW_5M,
    RATE_LIMIT_WINDOW_24H,
    RateLimitWindowCounts,
)
from app.modules.reviews.application.process_run import RunVcsInput
from app.modules.reviews.application.publish_run_review import (
    GITHUB_PUBLISH_TOOL,
    TRACE_GITHUB_REVIEW_ID,
    TRACE_REVIEW_EVENT,
    PublicationIdentity,
    PublishContext,
    publication_matches,
)
from app.modules.reviews.application.queue_messages import ReviewPublishPointer, StoredRunMessage
from app.modules.reviews.application.run_failures import RunCancelled, cancellation_reason
from app.modules.reviews.application.try_enqueue_webhook_run import PendingRunMessage
from app.modules.reviews.application.vcs_diff import PullRequestLocator
from app.modules.reviews.application.verdict import (
    HashedFinding,
    ReviewEvent,
    findings_hash,
    review_event,
    severity_counts,
)
from app.modules.reviews.infrastructure.bitbucket_run_origin import active_bitbucket_run_origin
from app.modules.reviews.infrastructure.models import (
    CodeChange,
    CodeChangeDiff,
    Comment,
    ContextPayload,
    FinalReviewResult,
    Finding,
    Run,
    RunAction,
)
from app.modules.reviews.infrastructure.publication_findings import published_finding_from_row
from app.modules.reviews.infrastructure.publication_plan import SavedPublicationPlan
from app.modules.reviews.infrastructure.run_action_records import insert_run_action
from app.modules.reviews.infrastructure.run_notifications import notify_run_state
from app.modules.reviews.infrastructure.run_origin import active_origin_condition, origin_active
from app.modules.reviews.infrastructure.run_origin_locks import lock_run_origin_row
from app.modules.reviews.infrastructure.run_repository import (
    diff_snapshot_from_code_change_diff,
    load_publication_diff_map,
)
from app.modules.reviews.infrastructure.saved_review_results import load_review_results
from app.modules.reviews.infrastructure.webhook_runs import SqlAlchemyWebhookRunStore
from app.modules.workspaces.infrastructure.models import Workspace

_ROW = (Run, CodeChange, Repository, ProviderInstallation)


def _joined(
    *, provider: bool = False
) -> Select[tuple[Run, CodeChange, Repository, ProviderInstallation]]:
    statement = (
        select(*_ROW)
        .join(CodeChange, Run.code_change_id == CodeChange.id)
        .join(Repository, CodeChange.repository_id == Repository.id)
        .join(
            ProviderInstallation,
            (
                Run.origin_provider_installation_id
                if provider
                else Repository.provider_installation_id
            )
            == ProviderInstallation.id,
        )
    )
    return statement.where(active_origin_condition()) if provider else statement


def _pointer_rows() -> Select[tuple[Run, CodeChange, Repository, ProviderInstallation]]:
    """Supported, active immutable origins; apply authority before a batch limit."""
    gitlab = active_gitlab_target_metadata().subquery()
    return (
        _joined(provider=True)
        .outerjoin(
            gitlab,
            and_(
                gitlab.c.origin_provider_installation_id == Run.origin_provider_installation_id,
                gitlab.c.workspace_id == ProviderInstallation.workspace_id,
                gitlab.c.repository_id == Repository.id,
                gitlab.c.project_id == Repository.external_id,
            ),
        )
        .where(
            or_(
                ProviderInstallation.provider == VcsProviderName.GITHUB,
                and_(
                    ProviderInstallation.provider == VcsProviderName.GITLAB,
                    gitlab.c.origin_provider_installation_id.is_not(None),
                ),
                and_(
                    ProviderInstallation.provider == VcsProviderName.BITBUCKET,
                    active_bitbucket_run_origin(),
                ),
            )
        )
    )


async def _origin_active(
    session: AsyncSession,
    run: Run,
    repository: Repository,
    installation: ProviderInstallation,
) -> bool:
    if not origin_active(run, repository, installation):
        return False
    if installation.provider != VcsProviderName.BITBUCKET:
        return True
    return (
        await session.scalar(
            _joined(provider=True)
            .with_only_columns(Run.id)
            .where(Run.id == run.id, active_bitbucket_run_origin())
        )
        is not None
    )


def _message(
    run: Run, pr: CodeChange, repository: Repository, installation: ProviderInstallation
) -> StoredRunMessage:
    return StoredRunMessage(
        run_id=run.id,
        workspace_id=installation.workspace_id,
        installation_id=installation.external_id,
        repository_id=repository.id,
        repository_external_id=repository.external_id,
        repository_full_name=repository.full_name,
        pr_number=pr.external_number,
        head_sha=run.head_sha,
        base_sha=run.base_sha,
        base_ref=run.base_ref or pr.target_branch,
        engine=run.engine.value,
        rule_version_id=run.rule_version_id,
        prompt_version_id=run.prompt_version_id,
        attempt=run.attempt + 1,
        requested_at=run.created_at,
        trigger=run.trigger,
        provider=installation.provider,
    )


def _hashed(finding: Finding) -> HashedFinding:
    return HashedFinding(
        path=finding.file_path,
        line_start=finding.line_start,
        line_end=finding.line_end,
        severity=finding.severity.value,
        category=finding.category.value,
        title=finding.title,
        body=finding.body,
        suggestion=finding.suggestion,
        inline=finding.inline_comment,
        rule_link=finding.rule_link,
    )


def _count_publication_actions(findings: Sequence[Finding]) -> tuple[int, int, int]:
    inline = sum(1 for item in findings if item.publication_action == "publish_inline")
    body = sum(1 for item in findings if item.publication_action == "publish_body")
    suppressed = sum(1 for item in findings if item.publication_action == "suppressed_duplicate")
    return inline, body, suppressed


async def _mark_persisting_threads(
    session: AsyncSession, run_id: UUID, publishable: Sequence[Finding]
) -> None:
    linked_ids = tuple(
        dict.fromkeys(
            item.linked_comment_id
            for item in publishable
            if item.publication_action == "suppressed_duplicate"
            and item.linked_comment_id is not None
        )
    )
    if not linked_ids:
        return
    await session.execute(
        update(Comment)
        .where(
            Comment.id.in_(linked_ids),
            Comment.thread_status.in_(("ACTIVE", "PERSISTING")),
        )
        .values(thread_status="PERSISTING", last_seen_run_id=run_id)
    )


async def _record_publication_receipts(
    session: AsyncSession,
    *,
    run_id: UUID,
    review_id: int,
    comment_ids: tuple[int, ...],
    findings_hash: str,
    inline: Sequence[Finding],
    publishable: Sequence[Finding],
    moved: frozenset[UUID],
) -> None:
    for item in inline:
        if item.id in moved:
            item.inline_comment = False
            item.publication_action = "publish_body"
    posted_inline = [item for item in inline if item.id not in moved]
    if len(comment_ids) == len(posted_inline):
        # GitHub returns review comments in submission order.
        for finding, comment_id in zip(posted_inline, comment_ids, strict=True):
            await session.execute(
                insert(Comment)
                .values(
                    finding_id=finding.id,
                    github_review_id=review_id,
                    github_comment_id=comment_id,
                    findings_hash=findings_hash,
                )
                .on_conflict_do_nothing()
            )
    await _mark_persisting_threads(session, run_id, publishable)
    for item in publishable:
        item.published = True


class SqlAlchemyRunLifecycleStore:
    """Repositories flush only; the use case commits. NOTIFY rides the same transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _notify(
        self,
        run_id: UUID,
        status: RunState,
        *,
        workspace_id: UUID | None = None,
    ) -> None:
        if workspace_id is not None:
            await SqlAlchemyWebhookRunStore(self._session).notify_run_updated(
                run_id,
                workspace_id,
                status.value,
            )
        else:
            await notify_run_state(self._session, run_id, status)

    async def _published_findings(self, run_id: UUID) -> list[Finding]:
        return list(
            (
                await self._session.scalars(
                    select(Finding)
                    .where(Finding.run_id == run_id, Finding.drop_reason.is_(None))
                    .order_by(Finding.created_at.asc(), Finding.id.asc())
                )
            ).all()
        )

    async def lock_for_claim(self, run_id: UUID) -> RunGuardSnapshot | None:
        row = await lock_run_origin_row(
            self._session,
            run_id,
            _joined()
            .add_columns(Workspace.daily_budget_usd)
            .join(Workspace, Workspace.id == ProviderInstallation.workspace_id)
            .where(Run.id == run_id),
        )
        if row is None:
            return None
        run, pr, repository, installation, daily_budget = row
        # RunGuard evaluates title keywords after taking FOR UPDATE OF runs. A separate
        # statement takes a fresh READ COMMITTED snapshot so an edited PR title committed
        # while claim waited on the Run lock is visible here without locking CodeChange.
        fresh_guard_row = (
            await self._session.execute(
                select(
                    CodeChange.title,
                    CodeChange.ai_review_labeled,
                    Repository.skip_title_keywords,
                )
                .join(Repository, CodeChange.repository_id == Repository.id)
                .where(CodeChange.id == pr.id)
            )
        ).one_or_none()
        pr_title = fresh_guard_row[0] if fresh_guard_row is not None else pr.title
        ai_review_labeled = (
            bool(fresh_guard_row[1]) if fresh_guard_row is not None else pr.ai_review_labeled
        )
        raw_keywords = (
            fresh_guard_row[2] if fresh_guard_row is not None else repository.skip_title_keywords
        )
        skip_title_keywords = tuple(raw_keywords) if raw_keywords else ()
        now = datetime.now(UTC)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        spent = await self._session.scalar(
            select(func.coalesce(func.sum(UsageEvent.cost_usd), 0)).where(
                UsageEvent.workspace_id == installation.workspace_id,
                UsageEvent.created_at >= day_start,
            )
        )
        return RunGuardSnapshot(
            run_id=run.id,
            workspace_id=installation.workspace_id,
            state=run.state.value,
            attempt=run.attempt,
            available_at=run.available_at,
            cancel_requested=run.cancel_requested,
            head_sha=run.head_sha,
            pr_head_sha=pr.head_sha,
            pr_open=pr.state == CodeChangeState.OPEN,
            repository_enabled=repository.enabled,
            origin_active=await _origin_active(self._session, run, repository, installation),
            daily_budget_usd=Decimal(daily_budget),
            spent_today_usd=Decimal(spent or 0),
            engine=run.engine.value,
            prompt_version_id=run.prompt_version_id,
            rule_version_id=run.rule_version_id,
            repository_id=repository.id,
            code_change_id=run.code_change_id,
            trigger=run.trigger,
            provider=installation.provider,
            pr_title=pr_title,
            ai_review_labeled=ai_review_labeled,
            skip_title_keywords=skip_title_keywords,
        )

    async def count_rate_limit_windows(
        self,
        *,
        run_id: UUID,
        workspace_id: UUID,
        repository_id: UUID | None,
        code_change_id: UUID | None,
        now: datetime,
    ) -> RateLimitWindowCounts:
        # Serialize concurrent T5 claims across PRs of the same workspace (INC §7.3.1).
        await self._session.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('rate_limit:' || :workspace_id))"),
            {"workspace_id": str(workspace_id)},
        )
        # Keep literal trigger predicates so PostgreSQL matches ix_runs_started_at_rate_limits.
        row = (
            await self._session.execute(
                text(
                    """
                    SELECT
                        COUNT(*) FILTER (
                            WHERE r.code_change_id = :code_change_id
                              AND r.started_at > :cutoff_5m
                        ) AS pr_5m,
                        COUNT(*) FILTER (
                            WHERE r.code_change_id = :code_change_id
                              AND r.started_at > :cutoff_1h
                        ) AS pr_1h,
                        COUNT(*) FILTER (
                            WHERE cc.repository_id = :repository_id
                              AND r.started_at > :cutoff_1h
                        ) AS repo_1h,
                        COUNT(*) FILTER (
                            WHERE cc.repository_id = :repository_id
                        ) AS repo_24h,
                        COUNT(*) FILTER (
                            WHERE r.started_at > :cutoff_1h
                        ) AS ws_1h,
                        COUNT(*) AS ws_24h
                    FROM runs r
                    JOIN code_changes cc ON cc.id = r.code_change_id
                    JOIN repositories repo ON repo.id = cc.repository_id
                    JOIN provider_installations pi ON pi.id = repo.provider_installation_id
                    WHERE pi.workspace_id = :workspace_id
                      AND r.id <> :current_run_id
                      AND r.started_at IS NOT NULL
                      AND r.started_at > :cutoff_24h
                      AND r.trigger IN ('webhook', 'manual')
                      AND r.state <> 'skipped'
                    """
                ),
                {
                    "workspace_id": workspace_id,
                    "repository_id": repository_id,
                    "code_change_id": code_change_id,
                    "current_run_id": run_id,
                    "cutoff_5m": now - RATE_LIMIT_WINDOW_5M,
                    "cutoff_1h": now - RATE_LIMIT_WINDOW_1H,
                    "cutoff_24h": now - RATE_LIMIT_WINDOW_24H,
                },
            )
        ).one()
        return RateLimitWindowCounts(
            pr_5m=int(row.pr_5m),
            pr_1h=int(row.pr_1h),
            repo_1h=int(row.repo_1h),
            repo_24h=int(row.repo_24h),
            ws_1h=int(row.ws_1h),
            ws_24h=int(row.ws_24h),
        )

    async def claim(
        self, run_id: UUID, *, worker_id: str, now: datetime, lease_until: datetime
    ) -> int:
        attempt = await self._session.scalar(
            update(Run)
            .where(Run.id == run_id, Run.state == RunState.QUEUED)
            .values(
                state=RunState.RUNNING,
                attempt=Run.attempt + 1,
                lease_until=lease_until,
                worker_id=worker_id,
                started_at=func.coalesce(Run.started_at, now),
                error_code=None,
                error_message=None,
            )
            .returning(Run.attempt)
        )
        if attempt is None:
            raise RuntimeError(f"run {run_id} left queued under its row lock")
        await self._notify(run_id, RunState.RUNNING)
        return attempt

    def _owned(self, from_state: str, worker_id: str | None, now: datetime) -> ColumnElement[bool]:
        condition = Run.state == RunState(from_state)
        if worker_id is not None:
            return and_(condition, Run.worker_id == worker_id)
        if from_state == RunState.RUNNING:
            # Without an owner only the reconciler may move a running Run: its lease expired.
            return and_(condition, Run.lease_until < now)
        return condition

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
        row = await lock_run_origin_row(
            self._session,
            run_id,
            _joined().where(Run.id == run_id).execution_options(populate_existing=True),
        )
        if row is None:
            return False
        publication_workspace_id: UUID | None = None
        if expected_publication is not None:
            if row[0].state != RunState.PUBLISHING:
                return False
            current = await self._publication_context(
                row[0],
                row[1],
                row[2],
                row[3],
                await self._published_findings(run_id),
            )
            if not publication_matches(expected_publication, current):
                return False
            assert current.publication_identity is not None
            publication_workspace_id = current.publication_identity.origin_workspace_id
            reason = cancellation_reason(
                pr_open=row[1].state == CodeChangeState.OPEN,
                head_current=row[0].head_sha == row[1].head_sha,
                cancel_requested=row[0].cancel_requested,
            )
            if reason is not None:
                state, error_code, error_message = "cancelled", reason, None
        if not await _origin_active(self._session, row[0], row[2], row[3]):
            state, error_code, error_message = (
                "cancelled",
                cancellation_reason(
                    pr_open=row[1].state == CodeChangeState.OPEN,
                    head_current=row[0].head_sha == row[1].head_sha,
                    cancel_requested=row[0].cancel_requested,
                )
                or "installation_unavailable"
                if expected_publication is not None
                else "installation_unavailable",
                None,
            )
        target = RunState(state)
        changed = await self._session.scalar(
            update(Run)
            .where(Run.id == run_id, self._owned(from_state, worker_id, now))
            .values(
                state=target,
                error_code=error_code,
                error_message=error_message,
                finished_at=now,
                lease_until=None,
            )
            .returning(Run.id)
        )
        if changed is None:
            return False
        await self._notify(run_id, target, workspace_id=publication_workspace_id)
        return True

    async def extend_lease(self, run_id: UUID, worker_id: str, lease_until: datetime) -> bool:
        changed = await self._session.scalar(
            update(Run)
            .where(
                Run.id == run_id,
                # T8 may commit publishing while the attempt is still returning.
                Run.state.in_([RunState.RUNNING, RunState.PUBLISHING]),
                Run.worker_id == worker_id,
            )
            .values(lease_until=lease_until)
            .returning(Run.id)
        )
        return changed is not None

    async def requeue(self, run_id: UUID, *, worker_id: str | None, available_at: datetime) -> bool:
        # Retirement/rebind must not turn an owned attempt into an orphaned queue row.
        row = await lock_run_origin_row(
            self._session,
            run_id,
            _joined().where(Run.id == run_id).execution_options(populate_existing=True),
        )
        if row is None:
            return False
        if not await _origin_active(self._session, row[0], row[2], row[3]):
            await self.finish(
                run_id,
                from_state="running",
                worker_id=worker_id,
                state="cancelled",
                error_code="installation_unavailable",
                error_message=None,
                now=datetime.now(UTC),
            )
            return False
        changed = await self._session.scalar(
            update(Run)
            .where(Run.id == run_id, self._owned("running", worker_id, available_at))
            .values(state=RunState.QUEUED, available_at=available_at, lease_until=None)
            .returning(Run.id)
        )
        if changed is None:
            return False
        await self._notify(run_id, RunState.QUEUED)
        return True

    async def provider_origin_active(self, run_id: UUID) -> bool:
        return (
            await self._session.scalar(
                _joined(provider=True)
                .with_only_columns(Run.id)
                .where(
                    Run.id == run_id,
                    or_(
                        ProviderInstallation.provider != VcsProviderName.BITBUCKET,
                        active_bitbucket_run_origin(),
                    ),
                )
            )
            is not None
        )

    async def cancellation_reason(self, run_id: UUID) -> str | None:
        row = (await self._session.execute(_joined().where(Run.id == run_id))).one_or_none()
        if row is None:
            return None
        run, pr, repository, installation = row
        if not await _origin_active(self._session, run, repository, installation):
            return "installation_unavailable"
        return cancellation_reason(
            pr_open=pr.state == CodeChangeState.OPEN,
            head_current=run.head_sha == pr.head_sha,
            cancel_requested=run.cancel_requested,
        )

    async def run_state(self, run_id: UUID) -> RunState | None:
        """Return ``Run.state`` for ``run_id``, or None when absent."""
        state: RunState | None = await self._session.scalar(
            select(Run.state).where(Run.id == run_id)
        )
        return state

    async def run_skip_keyword(self, run_id: UUID) -> str | None:
        """Return the matched title keyword for a ``title_keyword_matched`` skipped Run."""
        keyword: str | None = await self._session.scalar(
            select(Run.error_message).where(
                Run.id == run_id,
                Run.state == RunState.SKIPPED,
                Run.error_code == "title_keyword_matched",
            )
        )
        return keyword or None

    async def run_message(self, run_id: UUID) -> PendingRunMessage | None:
        row = (await self._session.execute(_pointer_rows().where(Run.id == run_id))).one_or_none()
        return None if row is None else _message(*row)

    async def check_run_report(self, run_id: UUID) -> CheckRunReport | None:
        row = (
            await self._session.execute(
                _joined(provider=True).where(
                    Run.id == run_id, ProviderInstallation.provider == "github"
                )
            )
        ).one_or_none()
        if row is None:
            return None
        run, _, repository, installation = row
        target = CheckRunTarget(
            installation.external_id, repository.full_name, run.head_sha, run.id
        )
        if run.state != RunState.SUCCEEDED:
            error_detail = (
                run.error_message
                if run.error_code == "title_keyword_matched" and run.error_message
                else policy_error_detail(run.error_message)
            )
            return CheckRunReport(
                target,
                run.state.value,
                run.attempt,
                run.error_code,
                error_detail=error_detail,
                provider=installation.provider,
            )
        findings = await self._published_findings(run_id)
        severities = [item.severity.value for item in findings]
        # A marked row is the historical flag. The stop is also summary-only when
        # every visible file is withheld or empty, so no row matches the mark.
        marked = await self._session.scalar(
            select(func.coalesce(func.bool_or(CodeChangeDiff.summary_only), False)).where(
                CodeChangeDiff.run_id == run_id
            )
        )
        context_summary = await self._session.scalar(
            select(ContextPayload.summary).where(ContextPayload.run_id == run_id)
        )
        summary_only = bool(marked) or is_summary_only_stop(context_summary)
        below_threshold = await self._session.scalar(
            select(func.count())
            .select_from(Finding)
            .where(Finding.run_id == run_id, Finding.drop_reason == "severity_threshold")
        )
        result = (
            await load_review_results(
                self._session,
                {run_id: run.head_sha},
                {run_id: severities},
            )
        )[run_id]
        inline, body_count, suppressed_count = _count_publication_actions(findings)
        verdict = None if summary_only else result.verdict
        return CheckRunReport(
            target,
            run.state.value,
            run.attempt,
            verdict=verdict,
            coverage_status=result.coverage.status.value,
            saved_summary=result.summary,
            severity_counts=severity_counts(severities),
            inline_count=inline,
            body_count=body_count,
            suppressed_count=suppressed_count,
            below_threshold_count=below_threshold or 0,
            summary_only=bool(summary_only),
            summary_reason=summary_only_reason_of(context_summary),
            provider=installation.provider,
            # Only a blocking verdict's conclusion depends on the event (§7).
            review_event=(
                await self._published_review_event(run_id) if verdict == "blocking" else None
            ),
        )

    async def _published_review_event(self, run_id: UUID) -> ReviewEvent | None:
        """The event GitHub accepted this Run's review with, from its publication trace (§7).

        Read back from ``run_actions`` so every re-render, RunGuard's included, shows the
        review that was posted, never the repository setting as it is now. For Runs with
        ``final_review_results``, T8 freezes ``review_event`` in ``publication_plan`` and T17
        reuses it, so every accepted step keeps the same event. For legacy Runs without a
        saved plan, T17 rebuilds from the current setting while GitHub keeps the first
        event, so ordering by index selects the original POST.
        """
        request = await self._session.scalar(
            select(RunAction.request)
            .where(
                RunAction.run_id == run_id,
                RunAction.tool == GITHUB_PUBLISH_TOOL,
                RunAction.response.has_key(TRACE_GITHUB_REVIEW_ID),
            )
            .order_by(RunAction.index)
            .limit(1)
        )
        event = None if request is None else request.get(TRACE_REVIEW_EVENT)
        if event == "COMMENT":
            return "COMMENT"
        if event == "REQUEST_CHANGES":
            return "REQUEST_CHANGES"
        return None

    async def _publish_pointer(self, run: Run, repository: Repository) -> ReviewPublishPointer:
        saved = await self._session.get(FinalReviewResult, run.id)
        if saved is not None:
            plan = SavedPublicationPlan.from_json(saved.publication_plan)
            return ReviewPublishPointer(
                run_id=run.id,
                head_sha=plan.head_sha,
                findings_hash=plan.findings_hash,
                review_event=plan.review_event,
            )
        findings = await self._published_findings(run.id)
        result = (
            await load_review_results(
                self._session,
                {run.id: run.head_sha},
                {run.id: [item.severity.value for item in findings]},
            )
        )[run.id]
        return ReviewPublishPointer(
            run_id=run.id,
            head_sha=run.head_sha,
            findings_hash=findings_hash(_hashed(item) for item in findings),
            review_event=review_event(repository.review_event.value, result.verdict),
        )

    async def publish_context(self, run_id: UUID) -> PublishContext | None:
        row = (await self._session.execute(_joined().where(Run.id == run_id))).one_or_none()
        if row is None:
            return None
        run, pr, repository, installation = row
        findings = await self._published_findings(run_id)
        return await self._publication_context(run, pr, repository, installation, findings)

    async def _publication_context(
        self,
        run: Run,
        pr: CodeChange,
        repository: Repository,
        installation: ProviderInstallation,
        findings: list[Finding],
    ) -> PublishContext:
        saved = await self._session.get(FinalReviewResult, run.id)
        plan = None if saved is None else SavedPublicationPlan.from_json(saved.publication_plan)
        active = await _origin_active(self._session, run, repository, installation)
        original = installation if installation.id == run.origin_provider_installation_id else None
        if original is None and run.origin_provider_installation_id is not None:
            # Same owned SQL session; the locked callers already hold this ORIGINAL
            # installation before Repository/Run. Never adopt a replacement tenant.
            original = await self._session.get(
                ProviderInstallation,
                run.origin_provider_installation_id,
                populate_existing=True,
            )
        identity = (
            PublicationIdentity(
                original.id,
                original.workspace_id,
                original.external_id,
                original.provider,
                repository.id,
                pr.id,
                run.base_sha,
            )
            if original is not None
            else None
        )
        provider = installation.provider
        repository_uuid = (
            await self._session.scalar(
                select(BitbucketRunOrigin.repository_uuid).where(
                    BitbucketRunOrigin.run_id == run.id
                )
            )
            if provider == VcsProviderName.BITBUCKET and active
            else None
        )
        diff_map = (
            await load_publication_diff_map(self._session, run.id)
            if plan is None and provider in {VcsProviderName.GITLAB, VcsProviderName.BITBUCKET}
            else None
        )
        return PublishContext(
            run_id=run.id,
            state=run.state.value,
            cancel_requested=run.cancel_requested,
            head_sha=run.head_sha,
            pr_head_sha=pr.head_sha,
            pr_open=pr.state == CodeChangeState.OPEN,
            origin_active=active,
            installation_id=installation.external_id if active else None,
            repository_full_name=repository.full_name,
            pr_number=pr.external_number,
            review_body=run.review_body or "" if plan is None else plan.review_body,
            findings=(
                tuple(
                    published_finding_from_row(item, diff_map, provider=provider)
                    for item in findings
                    if item.inline_comment
                )
                if plan is None
                else plan.findings
            ),
            findings_hash=(
                findings_hash(_hashed(item) for item in findings)
                if plan is None
                else plan.findings_hash
            ),
            review_event=None if plan is None else plan.review_event,
            provider=installation.provider,
            project_id=repository.external_id,
            workspace_id=installation.workspace_id if active else None,
            publication_identity=identity,
            vcs_input=RunVcsInput(
                pr.id,
                repository.id,
                run.head_sha,
                run.base_sha,
                PullRequestLocator(
                    installation.external_id,
                    repository.full_name,
                    pr.external_number,
                    provider=installation.provider,
                    origin_provider_installation_id=run.origin_provider_installation_id,
                    repository_external_id=repository.external_id,
                    repository_uuid=repository_uuid,
                ),
                base_ref=run.base_ref
                if installation.provider in {VcsProviderName.BITBUCKET, VcsProviderName.GITLAB}
                else None,
            )
            if active
            else None,
        )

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
        """T14 under the Run lock; a cancel or push seen during the POST wins (T15).

        An active origin records the submitted findings and comment ids. A retired
        or replaced origin cancels without altering those historical payloads.
        """
        row = await lock_run_origin_row(
            self._session,
            run_id,
            _joined().where(Run.id == run_id).execution_options(populate_existing=True),
        )
        if row is None or row[0].state != RunState.PUBLISHING:
            return None
        run, pr, repository, installation = row
        findings = await self._published_findings(run_id)
        publication_workspace_id: UUID | None = None
        if expected_publication is not None:
            current = await self._publication_context(run, pr, repository, installation, findings)
            if not publication_matches(expected_publication, current):
                return None
            assert current.publication_identity is not None
            publication_workspace_id = current.publication_identity.origin_workspace_id
        if not await _origin_active(self._session, run, repository, installation):
            run.state = RunState.CANCELLED
            run.error_code = (
                cancellation_reason(
                    pr_open=pr.state == CodeChangeState.OPEN,
                    head_current=run.head_sha == pr.head_sha,
                    cancel_requested=run.cancel_requested,
                )
                or "installation_unavailable"
                if expected_publication is not None
                else "installation_unavailable"
            )
            run.finished_at = now
            run.lease_until = None
            await self._session.flush()
            await self._notify(run_id, RunState.CANCELLED, workspace_id=publication_workspace_id)
            return RunState.CANCELLED.value
        pr_head_sha, pr_state = pr.head_sha, pr.state
        inline = [item for item in findings if item.inline_comment]
        publishable = findings
        saved = await self._session.get(FinalReviewResult, run_id)
        if saved is not None:
            plan = SavedPublicationPlan.from_json(saved.publication_plan)
            by_id = {item.id: item for item in findings}
            frozen_ids = plan.finding_ids
            ordered_ids = plan.inline_finding_ids
            if (
                len(frozen_ids) != len(set(frozen_ids))
                or not set(frozen_ids) <= by_id.keys()
                or len(ordered_ids) != len(set(ordered_ids))
                or not set(ordered_ids) <= set(frozen_ids)
            ):
                return None
            inline = [by_id[finding_id] for finding_id in ordered_ids]
            publishable = [by_id[finding_id] for finding_id in frozen_ids]
            for item in inline:
                item.inline_comment = True
        await _record_publication_receipts(
            self._session,
            run_id=run_id,
            review_id=review_id,
            comment_ids=comment_ids,
            findings_hash=findings_hash,
            inline=inline,
            publishable=publishable,
            moved=frozenset(moved_to_body_finding_ids),
        )
        reason = cancellation_reason(
            pr_open=pr_state == CodeChangeState.OPEN,
            head_current=run.head_sha == pr_head_sha,
            cancel_requested=run.cancel_requested,
        )
        final = RunState.SUCCEEDED if reason is None else RunState.CANCELLED
        run.state = final
        run.error_code = reason
        run.finished_at = now
        run.lease_until = None
        await self._session.flush()
        await self._notify(run_id, final, workspace_id=publication_workspace_id)
        return final.value

    @staticmethod
    def _stale(now: datetime, available_before: datetime) -> ColumnElement[bool]:
        return or_(
            and_(Run.state == RunState.QUEUED, Run.available_at < available_before),
            and_(Run.state.in_([RunState.RUNNING, RunState.PUBLISHING]), Run.lease_until < now),
        )

    async def stale_inactive_origins(
        self, now: datetime, available_before: datetime, limit: int
    ) -> tuple[UUID, ...]:
        """Discover retired work without ever projecting a replacement provider pointer."""
        inactive = or_(
            Run.origin_provider_installation_id.is_(None),
            Run.origin_provider_installation_id != Repository.provider_installation_id,
            ProviderInstallation.deleted_at.is_not(None),
            Repository.installation_available.is_(False),
            and_(
                ProviderInstallation.provider == VcsProviderName.BITBUCKET,
                ~active_bitbucket_run_origin(),
            ),
        )
        candidates = await self._session.scalars(
            _joined()
            .with_only_columns(Run.id)
            .where(self._stale(now, available_before), inactive)
            .order_by(Run.id)
            .limit(limit)
        )
        return tuple(candidates.all())

    async def retire_stale_origin(
        self, run_id: UUID, now: datetime, available_before: datetime
    ) -> bool:
        # One candidate per transaction: never acquire another origin after a Run,
        # since OAuth locks every affected installation before Repository/Run rows.
        row = await lock_run_origin_row(
            self._session,
            run_id,
            _joined()
            .where(Run.id == run_id, self._stale(now, available_before))
            .execution_options(populate_existing=True),
        )
        if row is None or await _origin_active(self._session, row[0], row[2], row[3]):
            return False
        return await self.finish(
            run_id,
            from_state=row[0].state.value,
            worker_id=None,
            state="cancelled",
            error_code="installation_unavailable",
            error_message=None,
            now=now,
        )

    async def expired_running(self, now: datetime, limit: int) -> tuple[tuple[UUID, int], ...]:
        rows = await self._session.execute(
            select(Run.id, Run.attempt)
            .where(Run.state == RunState.RUNNING, Run.lease_until < now)
            .order_by(Run.lease_until)
            .limit(limit)
        )
        return tuple((run_id, attempt) for run_id, attempt in rows)

    async def expired_publishing(
        self, now: datetime, limit: int
    ) -> tuple[ReviewPublishPointer, ...]:
        rows = (
            await self._session.execute(
                _pointer_rows()
                .where(Run.state == RunState.PUBLISHING, Run.lease_until < now)
                .order_by(Run.lease_until)
                .limit(limit)
            )
        ).all()
        return tuple(
            [await self._publish_pointer(run, repository) for run, _, repository, _ in rows]
        )

    async def stale_queued(
        self, available_before: datetime, limit: int
    ) -> tuple[PendingRunMessage, ...]:
        rows = (
            await self._session.execute(
                _pointer_rows()
                .where(
                    Run.state == RunState.QUEUED,
                    Run.available_at < available_before,
                    # review.run.deep has no consumer until phase 3 (SD §13).
                    Run.engine == Engine.FAST,
                )
                .order_by(Run.available_at)
                .limit(limit)
            )
        ).all()
        return tuple(_message(*row) for row in rows)


class SqlAlchemyRunLifecycleUnitOfWork(SqlAlchemyUnitOfWork):
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        super().__init__(session_factory)

    @property
    def runs(self) -> SqlAlchemyRunLifecycleStore:
        return SqlAlchemyRunLifecycleStore(self.session)


class SqlAlchemyRunTraceStore:
    """``run_actions`` records and ``context_payloads``; flushes, the use case commits."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add_action(
        self,
        run_id: UUID,
        tool: str,
        request: dict[str, Any],
        response: Any,
        started_at: datetime,
        duration_ms: int,
    ) -> None:
        await insert_run_action(
            self._session,
            run_id=run_id,
            tool=tool,
            request=request,
            response=response,
            started_at=started_at,
            duration_ms=duration_ms,
        )

    async def save_context_payload(self, run_id: UUID, summary: dict[str, Any]) -> None:
        # Context is durable review input, not an append-only provider audit.
        await self._require_running_origin(run_id)
        # Schema 2: the response of the stage's context.build (#168 part 6); schema 1 rows
        # hold the summary of the removed review prompt read. A retry rewrites both.
        await self._session.execute(
            insert(ContextPayload)
            .values(run_id=run_id, schema_version=2, summary=summary, s3_ref=None)
            .on_conflict_do_update(
                index_elements=[ContextPayload.run_id],
                set_={"summary": summary, "schema_version": 2},
            )
        )

    async def save_summary_only_stop(
        self,
        run_id: UUID,
        summarize: Callable[[list[DiffSnapshot]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Flag the stop's rows, reload them, and store coverage of that reload.

        The caller builds the payload from the reloaded rows inside this transaction,
        so the digest matches the rows publication reads. No network call.
        """
        await self._require_running_origin(run_id)
        await self._mark_summary_only_rows(run_id)
        return await self._reload_and_save_payload(run_id, summarize)

    async def save_without_text_payload(
        self,
        run_id: UUID,
        summarize: Callable[[list[DiffSnapshot]], dict[str, Any]],
    ) -> dict[str, Any]:
        """Clear review patches on no-text runs without setting summary_only, then store."""
        await self._require_running_origin(run_id)
        await self._session.execute(
            update(CodeChangeDiff)
            .where(CodeChangeDiff.run_id == run_id, CodeChangeDiff.review_patch.is_not(None))
            .values(review_patch=None)
        )
        return await self._reload_and_save_payload(run_id, summarize)

    async def _reload_and_save_payload(
        self,
        run_id: UUID,
        summarize: Callable[[list[DiffSnapshot]], dict[str, Any]],
    ) -> dict[str, Any]:
        await self._session.flush()
        rows = (
            await self._session.scalars(
                select(CodeChangeDiff)
                .where(CodeChangeDiff.run_id == run_id)
                .order_by(CodeChangeDiff.filename.asc())
                .execution_options(populate_existing=True)
            )
        ).all()
        summary = summarize([diff_snapshot_from_code_change_diff(row) for row in rows])
        await self._session.execute(
            insert(ContextPayload)
            .values(run_id=run_id, schema_version=2, summary=summary, s3_ref=None)
            .on_conflict_do_update(
                index_elements=[ContextPayload.run_id],
                set_={"summary": summary, "schema_version": 2},
            )
        )
        return summary

    async def _require_running_origin(self, run_id: UUID) -> None:
        row = await lock_run_origin_row(
            self._session,
            run_id,
            _joined().where(Run.id == run_id).execution_options(populate_existing=True),
        )
        if row is None or not await _origin_active(self._session, row[0], row[2], row[3]):
            raise RunCancelled("installation_unavailable")
        if row[0].state != RunState.RUNNING:
            raise RunCancelled("run_inactive")

    async def _mark_summary_only_rows(self, run_id: UUID) -> None:
        """Flag model input. A withheld row and a proven empty file stay as stored.

        A withheld row has no model patch and no omission (a mask, a built-in exclusion
        that was not given an omission). ``empty_file`` stays too: ``summary_only`` would
        cancel that proof. A row that still has a model patch, or another omission, loses
        the model patch. A row the line threshold already flagged is left unchanged.
        """
        await self._session.execute(
            update(CodeChangeDiff)
            .where(
                CodeChangeDiff.run_id == run_id,
                CodeChangeDiff.summary_only.is_(False),
                or_(
                    CodeChangeDiff.review_patch.is_not(None),
                    and_(
                        CodeChangeDiff.omission_reason.is_not(None),
                        CodeChangeDiff.omission_reason != "empty_file",
                    ),
                ),
            )
            .values(summary_only=True, review_patch=None)
        )


class SqlAlchemyRunTraceUnitOfWork(SqlAlchemyUnitOfWork):
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        super().__init__(session_factory)

    @property
    def trace(self) -> SqlAlchemyRunTraceStore:
        return SqlAlchemyRunTraceStore(self.session)
