"""SQLAlchemy read projection for review runs."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from hashlib import sha256
from typing import Any
from typing import cast as type_cast
from uuid import UUID, uuid4

from sqlalchemy import (
    ColumnElement,
    String,
    and_,
    case,
    cast,
    func,
    or_,
    select,
    true,
    tuple_,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import aliased

from app.common.infrastructure.db.enums import RunState
from app.common.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.modules.analytics.infrastructure.models import UsageEvent
from app.modules.auth.application.scope import AuthScope
from app.modules.integrations.bitbucket.infrastructure.models import BitbucketRunOrigin
from app.modules.repositories.infrastructure.models import (
    ProviderInstallation,
    Repository,
    RuleVersion,
)
from app.modules.reviews.application.cancel_run import CancelRequestResult
from app.modules.reviews.application.check_runs import (
    is_summary_only_stop,
    summary_only_reason_of,
)
from app.modules.reviews.application.conventions import ActiveConventionsPrompt
from app.modules.reviews.application.diff_map import (
    DiffMap,
    IncompleteReason,
    VcsProviderName,
    vcs_provider_name,
)
from app.modules.reviews.application.finding_identity import (
    PublishedBodyEntry,
    PublishedInlineEntry,
)
from app.modules.reviews.application.findings_post_processor import (
    ProcessedFinding,
    ProcessedReviewOutput,
)
from app.modules.reviews.application.get_run import FindingView, RunReview
from app.modules.reviews.application.get_run_actions import RunAction as RunActionProjection
from app.modules.reviews.application.get_run_actions import RunActionResponse
from app.modules.reviews.application.get_run_comments import PublishedComment
from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.get_run_file_lines import BlobCacheKey
from app.modules.reviews.application.list_runs import RunCursor, RunListItem, RunProvider, RunUsage
from app.modules.reviews.application.policy_errors import policy_diagnostic_from_run
from app.modules.reviews.application.policy_snapshot import (
    CallManifest,
    ManifestBlock,
    RecoveryKind,
    SourceRole,
)
from app.modules.reviews.application.post_processing_diff_map import diff_map_from_snapshots
from app.modules.reviews.application.process_run import (
    RunConventionsInput,
    RunDiffInput,
    RunVcsInput,
)
from app.modules.reviews.application.prompt_builder import review_rule_from_stored
from app.modules.reviews.application.review_output import (
    FindingPostProcessingInput,
    ReviewOutput,
    ReviewPublication,
)
from app.modules.reviews.application.review_path import ReviewBinding
from app.modules.reviews.application.run_coverage import (
    read_context_coverage_pins,
    restore_context_coverage,
)
from app.modules.reviews.application.run_events import RunChange
from app.modules.reviews.application.run_failures import (
    RunCancelled,
    context_degradation_note_from_response,
)
from app.modules.reviews.application.store_review_output import (
    AcceptedReviewCheckpoint,
    FinalizedReviewPlan,
    PublishingGuard,
)
from app.modules.reviews.application.vcs_diff import PullRequestLocator
from app.modules.reviews.infrastructure.bitbucket_run_origin import (
    active_bitbucket_run_origin,
    bitbucket_run_origin_active,
)
from app.modules.reviews.infrastructure.models import (
    CodeChange,
    CodeChangeDiff,
    Comment,
    ContextManifest,
    FinalReviewResult,
    Finding,
    PromptVersion,
    ReviewCandidateCheckpoint,
    Run,
    RunAction,
    RunActionResponseBody,
)
from app.modules.reviews.infrastructure.publication_findings import published_finding_from_row
from app.modules.reviews.infrastructure.publication_plan import SavedPublicationPlan
from app.modules.reviews.infrastructure.run_action_records import insert_run_action
from app.modules.reviews.infrastructure.run_notifications import notify_run_state
from app.modules.reviews.infrastructure.run_origin import active_origin_condition, origin_active
from app.modules.reviews.infrastructure.run_origin_locks import lock_run_origin_row
from app.modules.reviews.infrastructure.saved_review_results import (
    load_review_results,
    summary_only_projection,
)
from app.modules.reviews.infrastructure.severity_threshold import severity_threshold_value
from app.modules.workspaces.infrastructure.repository_access import repository_access_predicate


def authorized_run(scope: AuthScope | None, *, allow_unscoped: bool = False) -> ColumnElement[bool]:
    """A Run is visible when the claim and grants give access to its repository."""
    if scope is None:
        if not allow_unscoped:
            raise ValueError("Run authorization requires an AuthScope unless allow_unscoped=True")
        return true()
    return (
        select(1)
        .select_from(CodeChange)
        .join(Repository, Repository.id == CodeChange.repository_id)
        .where(CodeChange.id == Run.code_change_id, repository_access_predicate(scope))
        .correlate(Run)
        .exists()
    )


def _run_vcs_input_from_row(row: Any) -> RunVcsInput:
    return RunVcsInput(
        row[0],
        row[1],
        row[2],
        row[3],
        PullRequestLocator(
            row[4],
            row[5],
            row[6],
            provider=row[7],
            origin_provider_installation_id=row[8],
            repository_external_id=row[9],
            repository_uuid=row[10],
        ),
        base_ref=row[11] if row[7] in {VcsProviderName.BITBUCKET, VcsProviderName.GITLAB} else None,
    )


class SqlAlchemyRunRepository:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        scope: AuthScope | None = None,
        *,
        allow_unscoped: bool = False,
        session: AsyncSession | None = None,
    ) -> None:
        if scope is None and not allow_unscoped:
            raise ValueError(
                "SqlAlchemyRunRepository requires an AuthScope unless allow_unscoped=True"
            )
        self._session_factory = session_factory
        self._session = session
        self._scope = scope
        self._allow_unscoped = allow_unscoped

    @asynccontextmanager
    async def _session_scope(self) -> AsyncIterator[AsyncSession]:
        if self._session is not None:
            yield self._session
        else:
            assert self._session_factory is not None
            async with self._session_factory() as session:
                yield session

    def _authorized_run(self) -> ColumnElement[bool]:
        return authorized_run(self._scope, allow_unscoped=self._allow_unscoped)

    async def run_updated_at(self, run_id: UUID) -> datetime | None:
        """One scoped query: `updated_at` of a visible Run (its SSE event id), else `None`."""
        statement = select(Run.updated_at).where(Run.id == run_id, self._authorized_run())
        async with self._session_scope() as session:
            updated_at: datetime | None = await session.scalar(statement)
        return updated_at

    async def runs_updated_after(self, after: datetime, limit: int) -> list[RunChange]:
        """Visible Runs changed after `after`, oldest first; the newest `limit` on overflow."""
        statement = (
            select(Run.id, Run.state, Run.updated_at)
            .where(Run.updated_at > after, self._authorized_run())
            .order_by(Run.updated_at.desc(), Run.id.desc())
            .limit(limit)
        )
        async with self._session_scope() as session:
            rows = (await session.execute(statement)).all()
        return [
            RunChange(run_id, state.value, updated_at)
            for run_id, state, updated_at in reversed(rows)
        ]

    async def list_runs(
        self,
        *,
        status: str | None,
        repository: str | None,
        cursor: RunCursor | None,
        limit: int,
    ) -> list[RunListItem]:
        latest_model = (
            select(UsageEvent.model)
            .where(UsageEvent.run_id == Run.id)
            .order_by(UsageEvent.created_at.desc(), UsageEvent.id.desc())
            .limit(1)
            .scalar_subquery()
        )
        action_count = (
            select(func.count())
            .select_from(RunAction)
            .where(RunAction.run_id == Run.id)
            .scalar_subquery()
        )
        tokens_in, tokens_out, cost_usd = self._usage_totals()
        summary_only = summary_only_projection()
        policy_diagnostic = self._policy_diagnostic_projection()
        statement = (
            select(
                Run,
                CodeChange,
                Repository.full_name,
                latest_model,
                action_count,
                summary_only,
                tokens_in,
                tokens_out,
                cost_usd,
                # Runs predating the origin migration have NULL origin; they are GitHub.
                func.coalesce(ProviderInstallation.provider, "github"),
                policy_diagnostic,
            )
            .join(CodeChange, Run.code_change_id == CodeChange.id)
            .join(Repository, CodeChange.repository_id == Repository.id)
            .outerjoin(
                ProviderInstallation,
                Run.origin_provider_installation_id == ProviderInstallation.id,
            )
            .where(self._authorized_run())
            .order_by(Run.created_at.desc(), Run.id.desc())
            .limit(limit)
        )
        if status is not None:
            statement = statement.where(Run.state == status)
        if repository is not None:
            statement = statement.where(Repository.full_name == repository)
        if cursor is not None:
            # A row comparison is an index condition on ix_runs_created_id; the equivalent
            # OR of two predicates is only a filter, read from the newest run down (#456).
            statement = statement.where(
                tuple_(Run.created_at, Run.id) < (cursor.created_at, cursor.id)
            )

        async with self._session_scope() as session:
            rows = (await session.execute(statement)).all()
        return [self._to_run_list_item(*row) for row in rows]

    async def get_run(self, run_id: UUID) -> RunListItem | None:
        latest_model = (
            select(UsageEvent.model)
            .where(UsageEvent.run_id == Run.id)
            .order_by(UsageEvent.created_at.desc(), UsageEvent.id.desc())
            .limit(1)
            .scalar_subquery()
        )
        action_count = (
            select(func.count())
            .select_from(RunAction)
            .where(RunAction.run_id == Run.id)
            .scalar_subquery()
        )
        tokens_in, tokens_out, cost_usd = self._usage_totals()
        summary_only = summary_only_projection()
        policy_diagnostic = self._policy_diagnostic_projection()
        statement = (
            select(
                Run,
                CodeChange,
                Repository.full_name,
                latest_model,
                action_count,
                summary_only,
                tokens_in,
                tokens_out,
                cost_usd,
                func.coalesce(ProviderInstallation.provider, "github"),
                policy_diagnostic,
            )
            .join(CodeChange, Run.code_change_id == CodeChange.id)
            .join(Repository, CodeChange.repository_id == Repository.id)
            .outerjoin(
                ProviderInstallation,
                Run.origin_provider_installation_id == ProviderInstallation.id,
            )
            .where(Run.id == run_id)
            .where(self._authorized_run())
        )
        async with self._session_scope() as session:
            row = (await session.execute(statement)).one_or_none()
        return self._to_run_list_item(*row) if row is not None else None

    async def get_run_review(self, run_id: UUID) -> RunReview | None:
        async with self._session_scope() as session:
            row = (
                await session.execute(
                    select(CodeChange, Run.head_sha, Run.state)
                    .join(Run, Run.code_change_id == CodeChange.id)
                    .where(Run.id == run_id, self._authorized_run())
                )
            ).one_or_none()
            if row is None:
                return None
            pr, head_sha, state = row
            findings = (
                await session.scalars(
                    select(Finding)
                    .where(
                        Finding.run_id == run_id,
                        Finding.published.is_(True),
                        Finding.drop_reason.is_(None),
                    )
                    .order_by(Finding.created_at.asc(), Finding.id.asc())
                )
            ).all()
            result = None
            if state is RunState.SUCCEEDED:
                result = (
                    await load_review_results(
                        session,
                        {run_id: head_sha},
                        {run_id: [item.severity.value for item in findings]},
                    )
                ).get(run_id)
            usage_calls = await session.scalar(
                select(func.count(UsageEvent.id)).where(UsageEvent.run_id == run_id)
            )
        return RunReview(
            author=pr.author_login,
            head_ref=pr.source_branch,
            base_ref=pr.target_branch,
            findings=[
                FindingView(
                    comment=self._to_published_comment(item),
                    side=item.side.value,
                    suggestion=item.suggestion,
                    confidence=float(item.confidence),
                )
                for item in findings
            ],
            summary=result.summary if result is not None else None,
            saved_result=result,
            usage_calls=int(usage_calls or 0),
        )

    async def get_published_comments(self, run_id: UUID) -> list[PublishedComment] | None:
        statement = (
            select(Run.id, Finding)
            .outerjoin(
                Finding,
                and_(Finding.run_id == Run.id, Finding.published.is_(True)),
            )
            .where(Run.id == run_id)
            .where(self._authorized_run())
            .order_by(Finding.created_at.asc(), Finding.id.asc())
        )
        async with self._session_scope() as session:
            rows = (await session.execute(statement)).all()
        if not rows:
            return None
        return [self._to_published_comment(finding) for _, finding in rows if finding is not None]

    async def get_run_actions(self, run_id: UUID) -> list[RunActionProjection] | None:
        statement = (
            select(Run.id, RunAction)
            .outerjoin(RunAction, RunAction.run_id == Run.id)
            .where(Run.id == run_id)
            .where(self._authorized_run())
            .order_by(RunAction.index.asc())
        )
        async with self._session_scope() as session:
            rows = (await session.execute(statement)).all()
        if not rows:
            return None
        return [self._to_run_action(action) for _, action in rows if action is not None]

    async def get_run_action_response(self, run_id: UUID, index: int) -> RunActionResponse | None:
        statement = (
            select(RunAction.response, RunActionResponseBody.body)
            .join(Run, RunAction.run_id == Run.id)
            .outerjoin(
                RunActionResponseBody,
                and_(
                    RunActionResponseBody.run_id == RunAction.run_id,
                    cast(RunActionResponseBody.id, String) == RunAction.response_ref,
                ),
            )
            .where(Run.id == run_id, RunAction.index == index, self._authorized_run())
        )
        async with self._session_scope() as session:
            row = (await session.execute(statement)).one_or_none()
        if row is None:
            return None
        inline, stored = row
        return RunActionResponse(response=stored if stored is not None else inline)

    async def get_run_diff(self, run_id: UUID) -> list[DiffSnapshot] | None:
        statement = (
            select(Run.id, CodeChangeDiff)
            .outerjoin(
                CodeChangeDiff,
                CodeChangeDiff.run_id == Run.id,
            )
            .where(Run.id == run_id)
            .where(self._authorized_run())
            .order_by(CodeChangeDiff.filename.asc())
        )
        async with self._session_scope() as session:
            rows = (await session.execute(statement)).all()
        if not rows:
            return None
        return [self._to_diff_snapshot(snapshot) for _, snapshot in rows if snapshot is not None]

    async def get_run_snapshots(self, run_id: UUID) -> list[DiffSnapshot] | None:
        statement = (
            select(Run.diff_snapshotted_at, CodeChangeDiff)
            .outerjoin(CodeChangeDiff, CodeChangeDiff.run_id == Run.id)
            .where(Run.id == run_id)
            .where(self._authorized_run())
            .order_by(CodeChangeDiff.filename.asc())
        )
        async with self._session_scope() as session:
            rows = (await session.execute(statement)).all()
        if not rows or rows[0][0] is None:
            return None
        return [self._to_diff_snapshot(snapshot) for _, snapshot in rows if snapshot is not None]

    async def store_diff_snapshots(
        self,
        run_id: UUID,
        code_change_id: UUID,
        head_sha: str,
        snapshots: list[DiffSnapshot],
    ) -> list[DiffSnapshot]:
        if self._session is None:
            raise RuntimeError(
                "store_diff_snapshots() requires an active session within a Unit of Work"
            )
        session = self._session
        # Rebind takes source installation → Repository → Run. Protect the final
        # snapshot write with the same order after detached provider requests.
        row = await lock_run_origin_row(
            session,
            run_id,
            select(Run, Repository, ProviderInstallation)
            .join(CodeChange, CodeChange.id == Run.code_change_id)
            .join(Repository, Repository.id == CodeChange.repository_id)
            .outerjoin(
                ProviderInstallation,
                ProviderInstallation.id == Run.origin_provider_installation_id,
            )
            .where(Run.id == run_id)
            .execution_options(populate_existing=True),
        )
        if row is None or row[0].code_change_id != code_change_id or row[0].head_sha != head_sha:
            raise ValueError("run revision changed before diff snapshot storage")
        run, repository, installation = row
        if installation is None or not origin_active(run, repository, installation):
            raise RunCancelled("installation_unavailable")
        if (
            installation.provider == VcsProviderName.BITBUCKET
            and not await bitbucket_run_origin_active(session, run.id)
        ):
            raise RunCancelled("installation_unavailable")
        if run.state != RunState.RUNNING:
            raise RunCancelled("run_inactive")
        if run.diff_snapshotted_at is not None:
            rows = (
                await session.scalars(
                    select(CodeChangeDiff)
                    .where(CodeChangeDiff.run_id == run_id)
                    .order_by(CodeChangeDiff.filename.asc())
                )
            ).all()
            return [self._to_diff_snapshot(row) for row in rows]
        session.add_all(
            [
                CodeChangeDiff(
                    run_id=run_id,
                    code_change_id=code_change_id,
                    head_sha=head_sha,
                    filename=snapshot.filename,
                    patch=snapshot.patch,
                    review_patch=snapshot.review_patch,
                    blob_sha=snapshot.blob_sha,
                    status=snapshot.status,
                    previous_filename=snapshot.previous_filename,
                    additions=snapshot.additions,
                    deletions=snapshot.deletions,
                    changes=snapshot.changes,
                    omission_reason=snapshot.omission_reason,
                    summary_only=snapshot.summary_only,
                    unknown_line_counts=snapshot.unknown_line_counts,
                )
                for snapshot in snapshots
            ]
        )
        run.diff_snapshotted_at = datetime.now(UTC)
        await session.flush()
        return snapshots

    async def get_run_diff_input(self, run_id: UUID) -> RunDiffInput | None:
        statement = select(Run.code_change_id, Run.head_sha).where(Run.id == run_id)
        async with self._session_scope() as session:
            row = (await session.execute(statement)).one_or_none()
        if row is None:
            return None
        return RunDiffInput(code_change_id=row[0], head_sha=row[1])

    async def get_run_vcs_input(self, run_id: UUID) -> RunVcsInput | None:
        statement = (
            select(
                Run.code_change_id,
                CodeChange.repository_id,
                Run.head_sha,
                Run.base_sha,
                ProviderInstallation.external_id,
                Repository.full_name,
                CodeChange.external_number,
                ProviderInstallation.provider,
                Run.origin_provider_installation_id,
                Repository.external_id,
                BitbucketRunOrigin.repository_uuid,
                Run.base_ref,
            )
            .select_from(Run)
            .join(CodeChange, CodeChange.id == Run.code_change_id)
            .join(Repository, Repository.id == CodeChange.repository_id)
            .join(
                ProviderInstallation, ProviderInstallation.id == Run.origin_provider_installation_id
            )
            .outerjoin(BitbucketRunOrigin, BitbucketRunOrigin.run_id == Run.id)
            .where(
                Run.id == run_id,
                active_origin_condition(),
                or_(
                    ProviderInstallation.provider != VcsProviderName.BITBUCKET,
                    active_bitbucket_run_origin(),
                ),
            )
        )
        async with self._session_scope() as session:
            row = (await session.execute(statement)).one_or_none()
        return None if row is None else _run_vcs_input_from_row(row)

    async def get_run_conventions_input(self, run_id: UUID) -> RunConventionsInput | None:
        # The review and conventions prompts the run pinned, beside the active conventions row.
        review_prompt = aliased(PromptVersion)
        pinned_conventions = aliased(PromptVersion)
        statement = (
            select(
                CodeChange.repository_id,
                PromptVersion.id,
                PromptVersion.content,
                RuleVersion.rules,
                Run.prompt_version_id,
                review_prompt.key,
                review_prompt.version,
                ProviderInstallation.provider,
                pinned_conventions.id,
                pinned_conventions.content,
            )
            .select_from(Run)
            .join(CodeChange, CodeChange.id == Run.code_change_id)
            .join(RuleVersion, RuleVersion.id == Run.rule_version_id)
            .join(review_prompt, review_prompt.id == Run.prompt_version_id)
            .outerjoin(
                pinned_conventions, pinned_conventions.id == Run.conventions_prompt_version_id
            )
            .outerjoin(
                ProviderInstallation, ProviderInstallation.id == Run.origin_provider_installation_id
            )
            .outerjoin(
                PromptVersion,
                and_(
                    PromptVersion.key == "review.conventions",
                    PromptVersion.is_active.is_(True),
                ),
            )
            .where(Run.id == run_id)
        )
        async with self._session_scope() as session:
            row = (await session.execute(statement)).one_or_none()
        if row is None:
            return None
        if row[1] is None or row[2] is None:
            # Also for a snapshot-path (v4) run, which generates with its pinned row: this one
            # read serves both paths before the policy load, and ``conventions_prompt`` is the
            # required legacy field. The seed keeps one active row per key, so only a broken
            # catalog fails here, with ``internal_error`` before any provider call.
            raise LookupError("active review.conventions prompt is missing")
        return RunConventionsInput(
            repository_id=row[0],
            conventions_prompt=ActiveConventionsPrompt(id=row[1], content=row[2]),
            rules=tuple(review_rule_from_stored(item) for item in row[3]),
            review_binding=ReviewBinding(row[4], row[5], f"v{row[6]}", row[7]),
            pinned_conventions_prompt=(
                None if row[8] is None else ActiveConventionsPrompt(id=row[8], content=row[9])
            ),
        )

    async def get_run_file_key(self, run_id: UUID, path: str) -> BlobCacheKey | None:
        statement = (
            select(CodeChange.repository_id, CodeChangeDiff.blob_sha)
            .select_from(Run)
            .join(CodeChange, CodeChange.id == Run.code_change_id)
            .join(
                CodeChangeDiff,
                and_(
                    CodeChangeDiff.run_id == Run.id,
                    CodeChangeDiff.filename == path,
                ),
            )
            .where(Run.id == run_id, CodeChangeDiff.blob_sha.is_not(None), self._authorized_run())
        )
        async with self._session_scope() as session:
            row = (await session.execute(statement)).one_or_none()
        if row is None:
            return None
        return BlobCacheKey(repository_id=row[0], blob_sha=row[1])

    async def request_cancel(self, run_id: UUID) -> CancelRequestResult:
        """Persist one cancellation decision while holding the run row lock.

        Queued work cannot have started and is cancelled immediately (T6); an
        attempted Run also gets a durable close signal for its check-run.  Running
        and publishing work remains in its current state until its worker sees
        ``cancel_requested`` at a checkpoint.  Terminal rows are intentionally
        left untouched, making retries idempotent.
        """
        if self._session is None:
            raise RuntimeError("request_cancel() requires an active session within a Unit of Work")
        session = self._session
        run = await session.scalar(
            select(Run).where(Run.id == run_id, self._authorized_run()).with_for_update()
        )
        if run is None:
            return CancelRequestResult(found=False, changed=False)
        if run.state is RunState.QUEUED:
            now = datetime.now(UTC)
            run.state = RunState.CANCELLED
            run.error_code = "cancelled_by_user"
            run.finished_at = now
            if run.attempt >= 1:
                run.cancellation_signal_requested_at = now
            await session.flush()
            await notify_run_state(session, run_id, RunState.CANCELLED)
            return CancelRequestResult(found=True, changed=True, signal_requested=run.attempt >= 1)
        elif run.state in {RunState.RUNNING, RunState.PUBLISHING}:
            if run.cancel_requested:
                return CancelRequestResult(found=True, changed=False)
            run.cancel_requested = True
            await session.flush()
            return CancelRequestResult(found=True, changed=True)
        return CancelRequestResult(found=True, changed=False)

    @staticmethod
    def _coalesced_usage_sum(column: Any) -> ColumnElement[Any]:
        return func.coalesce(func.sum(column), 0)

    @staticmethod
    def _usage_totals() -> tuple[ColumnElement[int], ColumnElement[int], ColumnElement[Decimal]]:
        def total(column: Any) -> ColumnElement[Any]:
            return (
                select(SqlAlchemyRunRepository._coalesced_usage_sum(column))
                .where(UsageEvent.run_id == Run.id)
                .scalar_subquery()
            )

        return (
            total(UsageEvent.tokens_in),
            total(UsageEvent.tokens_out),
            total(UsageEvent.cost_usd),
        )

    @staticmethod
    def _policy_diagnostic_projection() -> ColumnElement[Any]:
        # Structured diagnostic recorded by traced_step on a policy failure (#204).
        return (
            select(RunAction.response["error"]["diagnostic"])
            .where(
                Run.state == RunState.FAILED,
                Run.error_code.startswith("policy_", autoescape=True),
                RunAction.run_id == Run.id,
                RunAction.response["error"]["diagnostic"].is_not(None),
            )
            .order_by(RunAction.index.desc(), RunAction.id.desc())
            .limit(1)
            .scalar_subquery()
        )

    @staticmethod
    def _to_diff_snapshot(row: CodeChangeDiff) -> DiffSnapshot:
        return DiffSnapshot(
            filename=row.filename,
            patch=row.patch,
            blob_sha=row.blob_sha,
            status=row.status,  # type: ignore[arg-type]
            previous_filename=row.previous_filename,
            additions=row.additions,
            deletions=row.deletions,
            changes=row.changes,
            omission_reason=row.omission_reason,
            review_patch=row.review_patch,
            summary_only=row.summary_only,
            unknown_line_counts=row.unknown_line_counts,
        )

    @staticmethod
    def _to_run_list_item(
        run: Run,
        code_change: CodeChange,
        repository_name: str,
        model: str | None,
        action_count: int,
        summary_only: bool,
        tokens_in: int,
        tokens_out: int,
        cost_usd: Decimal,
        provider: str,
        trace_diagnostic: dict[str, Any] | None = None,
    ) -> RunListItem:
        if provider not in {
            VcsProviderName.GITHUB,
            VcsProviderName.GITLAB,
            VcsProviderName.BITBUCKET,
        }:
            raise ValueError("unsupported repository provider")
        typed_provider = type_cast(RunProvider, provider)
        return RunListItem(
            id=run.id,
            status=run.state,
            engine=run.engine,
            attempt=run.attempt,
            cancel_requested=run.cancel_requested,
            started_at=run.started_at,
            finished_at=run.finished_at,
            error_code=run.error_code,
            model=model,
            action_count=action_count,
            repo=repository_name,
            number=code_change.external_number,
            title=code_change.title,
            url=code_change.web_url,
            head_sha=run.head_sha,
            created_at=run.created_at,
            trigger=run.trigger,
            summary_only=summary_only,
            provider=typed_provider,
            usage=RunUsage(
                tokens_in=int(tokens_in),
                tokens_out=int(tokens_out),
                cost_usd=Decimal(cost_usd),
            ),
            triggered_by=run.triggered_by,
            data_purged=run.data_purged_at is not None,
            policy_diagnostic=policy_diagnostic_from_run(
                status=run.state,
                error_code=run.error_code,
                error_message=run.error_message,
                provider=typed_provider,
                trace_diagnostic=trace_diagnostic,
            ),
        )

    @staticmethod
    def _to_published_comment(finding: Finding) -> PublishedComment:
        return PublishedComment(
            id=finding.id,
            file=finding.file_path,
            old_line=finding.line_start if finding.side.value == "LEFT" else None,
            new_line=finding.line_start if finding.side.value == "RIGHT" else None,
            end_line=finding.line_end,
            severity=finding.severity.value,
            category=finding.category.value,
            title=finding.title,
            body=finding.body,
            rule_name=finding.rule_name,
            created_at=finding.created_at,
        )

    @staticmethod
    def _to_run_action(action: RunAction) -> RunActionProjection:
        return RunActionProjection(
            id=action.id,
            run_id=action.run_id,
            index=action.index,
            tool=action.tool,
            request=action.request,
            response=action.response,
            response_ref=action.response_ref,
            started_at=action.started_at,
            duration_ms=action.duration_ms,
        )


def diff_snapshot_from_code_change_diff(row: CodeChangeDiff) -> DiffSnapshot:
    """Map a durable diff row to the snapshot shape used by publication DiffMap rebuild."""
    return SqlAlchemyRunRepository._to_diff_snapshot(row)


async def load_publication_diff_map(
    session: AsyncSession,
    run_id: UUID,
    *,
    snapshots: list[DiffSnapshot] | None = None,
    diff_old_sha: str | None = None,
    file_list_complete: bool = True,
    incomplete_reasons: tuple[IncompleteReason, ...] | None = None,
) -> DiffMap | None:
    """Rebuild DiffMap/v1 from durable snapshots for publish bucketing and GitLab coords.

    ``diff_old_sha`` defaults to ``None`` when omitted (without ``context.build``
    provenance, the rebuilt digest differs from ``context.build``).
    """
    row = (
        await session.execute(
            select(
                Run.head_sha,
                Run.base_sha,
                CodeChange.repository_id,
                CodeChange.external_number,
                ProviderInstallation.provider,
            )
            .join(CodeChange, CodeChange.id == Run.code_change_id)
            .join(Repository, Repository.id == CodeChange.repository_id)
            .join(
                ProviderInstallation,
                ProviderInstallation.id == Repository.provider_installation_id,
            )
            .where(Run.id == run_id)
        )
    ).one_or_none()
    if row is None:
        return None
    head_sha, base_sha, repository_id, external_number, provider = row
    if snapshots is None:
        snapshot_rows = (
            (
                await session.execute(
                    select(CodeChangeDiff)
                    .where(CodeChangeDiff.run_id == run_id)
                    .order_by(CodeChangeDiff.filename.asc())
                )
            )
            .scalars()
            .all()
        )
        snapshots = [diff_snapshot_from_code_change_diff(item) for item in snapshot_rows]
    return diff_map_from_snapshots(
        repository_id=repository_id,
        code_change_number=external_number,
        head_sha=head_sha,
        base_sha=base_sha,
        diff_old_sha=diff_old_sha,
        snapshots=snapshots,
        provider=vcs_provider_name(provider),
        file_list_complete=file_list_complete,
        incomplete_reasons=incomplete_reasons,
    )


class SqlAlchemyReviewOutputRepository:
    """Write adapter bound to a caller-owned SQLAlchemy unit of work."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def load_finalized_plan(self, run_id: UUID) -> FinalizedReviewPlan | None:
        saved = await self._session.get(FinalReviewResult, run_id)
        if saved is None:
            return None
        plan = SavedPublicationPlan.from_json(saved.publication_plan)
        return FinalizedReviewPlan(plan.head_sha, plan.findings_hash, plan.review_event)

    async def enter_publishing_from_final(self, run_id: UUID, *, lease_until: datetime) -> bool:
        run = await self._session.scalar(select(Run).where(Run.id == run_id).with_for_update())
        saved = await self._session.get(FinalReviewResult, run_id)
        if run is None or saved is None or run.state is not RunState.RUNNING:
            return False
        plan = SavedPublicationPlan.from_json(saved.publication_plan)
        if plan.head_sha != run.head_sha or plan.idempotency_key != run.idempotency_key:
            return False
        await self._record_publish_start(run, saved)
        run.state = RunState.PUBLISHING
        run.lease_until = lease_until
        await self._session.flush()
        await notify_run_state(self._session, run_id, RunState.PUBLISHING)
        return True

    async def _record_publish_start(self, run: Run, saved: FinalReviewResult) -> None:
        existing = await self._session.scalar(
            select(RunAction.id).where(
                RunAction.run_id == run.id,
                RunAction.tool == "review.publish_start",
                RunAction.request["attempt"].as_integer() == run.attempt,
            )
        )
        if existing is not None:
            return
        plan = SavedPublicationPlan.from_json(saved.publication_plan)
        await insert_run_action(
            self._session,
            run_id=run.id,
            tool="review.publish_start",
            request={
                "attempt": run.attempt,
                "source_attempt": saved.source_attempt,
                "final_result_id": str(run.id),
                "digest": saved.digest,
            },
            response={
                "head_sha": plan.head_sha,
                "findings_hash": plan.findings_hash,
                "review_event": plan.review_event,
            },
            started_at=datetime.now(UTC),
            duration_ms=0,
        )

    async def load_review_checkpoint(self, run_id: UUID) -> AcceptedReviewCheckpoint | None:
        checkpoint = await self._session.scalar(
            select(ReviewCandidateCheckpoint)
            .where(ReviewCandidateCheckpoint.run_id == run_id)
            .order_by(ReviewCandidateCheckpoint.attempt.desc())
            .limit(1)
        )
        if checkpoint is None:
            return None
        manifest: CallManifest | None = None
        if checkpoint.accepted_call_id is not None:
            saved_manifest = await self._session.scalar(
                select(ContextManifest).where(
                    ContextManifest.run_id == run_id,
                    ContextManifest.call_id == checkpoint.accepted_call_id,
                    ContextManifest.stage == "review",
                )
            )
            if saved_manifest is not None:
                blocks = []
                for value in saved_manifest.blocks:
                    block = dict(value)
                    block["source_role"] = SourceRole(block["source_role"])
                    block["shown_ranges"] = tuple(tuple(pair) for pair in block["shown_ranges"])
                    repository_id = block["repository_id"]
                    block["repository_id"] = (
                        UUID(repository_id) if isinstance(repository_id, str) else None
                    )
                    blocks.append(ManifestBlock(**block))
                manifest = CallManifest(
                    call_id=checkpoint.accepted_call_id,
                    stage="review",
                    blocks=tuple(blocks),
                    recovery_kind=type_cast(RecoveryKind, saved_manifest.recovery_kind),
                    run_id=run_id,
                )
        return AcceptedReviewCheckpoint(
            output=checkpoint.accepted_output,
            accepted_call_id=checkpoint.accepted_call_id,
            manifest=manifest,
            incomplete_paths=tuple(checkpoint.incomplete_paths),
            source_attempt=checkpoint.attempt,
            fitted_context=checkpoint.fitted_context,
        )

    async def checkpoint_review_candidates(
        self,
        run_id: UUID,
        *,
        model_output: dict[str, object],
        candidates: list[dict[str, object]],
        dropped: list[dict[str, object]],
        accepted_call_id: UUID | None,
        expected_attempt: int,
        incomplete_paths: tuple[str, ...],
        fitted_context: dict[str, object],
        started_at: datetime,
        duration_ms: int,
    ) -> None:
        """Persist the full private checkpoint and its bounded diagnostic actions."""
        run = await self._session.scalar(select(Run).where(Run.id == run_id).with_for_update())
        assert run is not None and run.state is RunState.RUNNING and run.attempt == expected_attempt
        existing = await self._session.scalar(
            select(ReviewCandidateCheckpoint)
            .where(ReviewCandidateCheckpoint.run_id == run_id)
            .order_by(ReviewCandidateCheckpoint.attempt.desc())
            .limit(1)
        )
        if existing is not None:
            changed = (
                existing.accepted_output != model_output
                or existing.fitted_context != fitted_context
                or existing.candidates != candidates
                or existing.dropped != dropped
                or existing.incomplete_paths != list(incomplete_paths)
                or existing.accepted_call_id != accepted_call_id
            )
            if existing.attempt == expected_attempt and changed:
                raise ValueError("accepted review checkpoint changed within attempt")
            if not changed:
                return
        payload = {
            "accepted_output": model_output,
            "fitted_context": fitted_context,
            "candidates": candidates,
            "dropped": dropped,
            "incomplete_paths": list(incomplete_paths),
        }
        digest = sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        checkpoint = ReviewCandidateCheckpoint(
            id=uuid4(),
            run_id=run_id,
            attempt=run.attempt,
            accepted_output=model_output,
            fitted_context=fitted_context,
            candidates=candidates,
            dropped=dropped,
            incomplete_paths=list(incomplete_paths),
            accepted_call_id=accepted_call_id,
            payload_sha256=digest,
        )
        self._session.add(checkpoint)
        await self._session.flush()
        request = {"attempt": run.attempt, "checkpoint_id": str(checkpoint.id), "digest": digest}
        await insert_run_action(
            self._session,
            run_id=run_id,
            tool="llm.review_output",
            request={
                **request,
                "accepted_call_id": None if accepted_call_id is None else str(accepted_call_id),
            },
            response=model_output,
            started_at=started_at,
            duration_ms=0,
        )
        await insert_run_action(
            self._session,
            run_id=run_id,
            tool="review.postprocess",
            request={**request, "phase": "candidate"},
            response={
                "candidate_ids": [item["candidate_id"] for item in candidates],
                "dropped": [
                    {"index": item["position"], "drop_reason": item["drop_reason"]}
                    for item in dropped
                ],
            },
            started_at=started_at,
            duration_ms=duration_ms,
        )

    async def get_post_processing_input(self, run_id: UUID) -> FindingPostProcessingInput | None:
        """Snapshot the durable diff and immutable rule version for post-processing.

        New runs use their creation-time pair; historical NULL pins read Repository live.
        """
        row = (
            await self._session.execute(
                select(
                    RuleVersion.rules,
                    Run.max_comments,
                    Run.severity_threshold,
                    Repository.max_comments,
                    Repository.severity_threshold,
                    Run.head_sha,
                    Repository.full_name,
                    ProviderInstallation.provider,
                )
                .select_from(Run)
                .join(RuleVersion, RuleVersion.id == Run.rule_version_id)
                .join(CodeChange, CodeChange.id == Run.code_change_id)
                .join(Repository, Repository.id == CodeChange.repository_id)
                .join(
                    ProviderInstallation,
                    ProviderInstallation.id == Repository.provider_installation_id,
                )
                .where(Run.id == run_id)
            )
        ).one_or_none()
        if row is None:
            return None
        (
            rules,
            max_comments,
            severity_threshold,
            live_cap,
            live_threshold,
            head_sha,
            full_name,
            provider,
        ) = row
        if max_comments is None and severity_threshold is None:
            max_comments, severity_threshold = live_cap, live_threshold
        durable = [
            diff_snapshot_from_code_change_diff(item)
            for item in (
                await self._session.execute(
                    select(CodeChangeDiff)
                    .where(CodeChangeDiff.run_id == run_id)
                    .order_by(CodeChangeDiff.filename.asc())
                )
            )
            .scalars()
            .all()
        ]
        context_row = await _load_context_coverage_row(self._session, run_id)
        request: object = None
        response_value: object = None
        if context_row is not None:
            request, inline, body = context_row
            response_value = body if body is not None else inline
        pins = read_context_coverage_pins(request, response_value, head_sha=head_sha)
        diff_map = await load_publication_diff_map(
            self._session,
            run_id,
            snapshots=durable,
            diff_old_sha=pins.diff_old_sha if pins is not None else None,
            file_list_complete=pins.file_list_complete if pins is not None else True,
            incomplete_reasons=pins.incomplete_reasons if pins is not None else None,
        )
        if diff_map is None:
            return None
        checked_paths = frozenset(
            item.filename for item in durable if item.review_patch is not None
        )
        coverage = restore_context_coverage(
            request, response_value, snapshots=durable, diff_map=diff_map, run_id=run_id
        )
        rule_names = frozenset(rule["name"] for rule in rules if isinstance(rule.get("name"), str))
        # This legacy adapter has no verified manifest: a snapshot row alone cannot
        # authorize v2 attribution. The verified publication path supplies its own allowlist.
        prior_inline, prior_body = await _load_prior_receipts(self._session, run_id, provider)
        return FindingPostProcessingInput(
            diff_map=diff_map,
            checked_paths=checked_paths,
            rule_names=rule_names,
            repository_max_inline=max_comments,
            severity_threshold=severity_threshold_value(severity_threshold),
            allowed_v2_rules=None,
            coverage=coverage,
            summary_only=(
                any(item.summary_only for item in durable) or is_summary_only_stop(response_value)
            ),
            summary_reason=summary_only_reason_of(response_value),
            context_degradation_note=context_degradation_note_from_response(response_value),
            github_repository_full_name=full_name if provider == "github" else None,
            prior_inline_comments=prior_inline,
            prior_body_findings=prior_body,
        )

    async def finalize_review(
        self,
        run_id: UUID,
        *,
        model_output: dict[str, object] | None,
        processed: ProcessedReviewOutput,
        result: dict[str, Any],
        review_event: str,
        findings_hash: str,
        verify_request: dict[str, Any] | None,
        verify_response: dict[str, Any] | None,
        started_at: datetime,
        duration_ms: int,
    ) -> None:
        """Commit one immutable result and publication plan while the Run is running."""
        run = await self._session.scalar(select(Run).where(Run.id == run_id).with_for_update())
        assert run is not None and run.state is RunState.RUNNING
        existing = await self._session.get(FinalReviewResult, run_id)
        if existing is not None:
            saved_plan = SavedPublicationPlan.from_json(existing.publication_plan)
            if (
                existing.result != result
                or saved_plan.review_event != review_event
                or saved_plan.findings_hash != findings_hash
                or saved_plan.review_body != processed.review_body
            ):
                raise ValueError("final review result changed on replay")
            return

        records = _final_finding_records(processed)
        rows = [_to_finding(run_id, item) for item in records]
        self._session.add_all(rows)
        await self._session.flush()
        inline = [row for row, item in zip(rows, records, strict=True) if item.bucket == "inline"]
        provider = await self._session.scalar(
            select(ProviderInstallation.provider)
            .join(Repository, Repository.provider_installation_id == ProviderInstallation.id)
            .join(CodeChange, CodeChange.repository_id == Repository.id)
            .where(CodeChange.id == run.code_change_id)
        )
        if provider is None:
            raise ValueError("finalization requires a publication provider")
        diff_map = (
            await load_publication_diff_map(self._session, run_id)
            if inline and provider in {VcsProviderName.GITLAB, VcsProviderName.BITBUCKET}
            else None
        )
        findings = []
        for row in inline:
            finding = asdict(published_finding_from_row(row, diff_map, provider=provider))
            finding["finding_id"] = str(row.id)
            findings.append(finding)
        plan = SavedPublicationPlan.from_json(
            {
                "head_sha": run.head_sha,
                "idempotency_key": run.idempotency_key,
                "review_event": review_event,
                "findings_hash": findings_hash,
                "review_body": processed.review_body,
                "finding_ids": [
                    str(row.id)
                    for row, item in zip(rows, records, strict=True)
                    if item.bucket != "dropped"
                ],
                "findings": findings,
            }
        )
        plan_json = plan.to_json()
        checkpoint = await self._session.scalar(
            select(ReviewCandidateCheckpoint)
            .where(ReviewCandidateCheckpoint.run_id == run_id)
            .order_by(ReviewCandidateCheckpoint.attempt.desc())
            .limit(1)
        )
        review_call_id = None if checkpoint is None else checkpoint.accepted_call_id
        verifier_value = None if verify_request is None else verify_request.get("accepted_call_id")
        verifier_call_id = UUID(verifier_value) if isinstance(verifier_value, str) else None
        digest = sha256(
            json.dumps(
                {"result": result, "publication_plan": plan_json},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        self._session.add(
            FinalReviewResult(
                run_id=run_id,
                source_attempt=run.attempt,
                accepted_review_call_id=review_call_id,
                accepted_verifier_call_id=verifier_call_id,
                result=result,
                publication_plan=plan_json,
                digest=digest,
            )
        )
        run.review_body = processed.review_body
        await self._session.flush()
        if checkpoint is None and model_output is not None:
            await insert_run_action(
                self._session,
                run_id=run_id,
                tool="llm.review_output",
                request={"attempt": run.attempt},
                response=model_output,
                started_at=started_at,
                duration_ms=0,
            )
        if verify_request is not None:
            await insert_run_action(
                self._session,
                run_id=run_id,
                tool="llm.verify",
                request={**verify_request, "attempt": run.attempt},
                response=verify_response,
                started_at=started_at,
                duration_ms=0,
            )
        await insert_run_action(
            self._session,
            run_id=run_id,
            tool="review.finalize",
            request={
                "attempt": run.attempt,
                "accepted_review_call_id": (
                    None if review_call_id is None else str(review_call_id)
                ),
                "accepted_verifier_call_id": (
                    None if verifier_call_id is None else str(verifier_call_id)
                ),
                "digest": digest,
            },
            response={
                key: value
                for key, value in result.items()
                if key not in {"findings", "severity_threshold", "max_inline"}
            },
            started_at=started_at,
            duration_ms=duration_ms,
        )

    async def store_review_output(
        self,
        run_id: UUID,
        model_output: dict[str, object] | None,
        parsed: ReviewOutput,
        processed: ProcessedReviewOutput,
    ) -> ReviewPublication | None:
        """Enter publishing using the committed final findings when available.

        ``model_output`` is the gateway's normalized answer (PIPELINE_SPEC §9); the raw
        provider answer stays only in the ``llm.call`` trace. None is a backend result
        without a model call (coverage none, #130 F5): no ``llm.review_output`` is written.
        """
        run = await self._session.scalar(select(Run).where(Run.id == run_id).with_for_update())
        if run is None or run.state in {RunState.SUCCEEDED, RunState.CANCELLED}:
            return None

        existing = await self._session.scalar(
            select(RunAction).where(
                RunAction.run_id == run_id,
                RunAction.tool == "llm.review_output",
            )
        )
        if existing is None and model_output is not None:
            await insert_run_action(
                self._session,
                run_id=run_id,
                tool="llm.review_output",
                request={},
                response=model_output,
                started_at=datetime.now(UTC),
                duration_ms=0,
            )
        if run.review_body is None:
            records = _final_finding_records(processed)
            finding_rows = [_to_finding(run_id, item) for item in records]
            self._session.add_all(finding_rows)
            run.review_body = processed.review_body
            run.state = RunState.PUBLISHING
            await self._session.flush()
            inline_rows = [item for item in finding_rows if item.inline_comment]
        else:
            inline_rows = list(
                (
                    await self._session.scalars(
                        select(Finding)
                        .where(Finding.run_id == run_id, Finding.inline_comment.is_(True))
                        .order_by(Finding.created_at.asc(), Finding.id.asc())
                    )
                ).all()
            )
            run.state = RunState.PUBLISHING
            await self._session.flush()

        # Legacy store_review_output serves the GitHub-only direct-publish path (no DiffMap
        # coordinate enrichment); rows are flushed first so item.id is populated.
        findings = tuple(
            published_finding_from_row(item, None, provider=VcsProviderName.GITHUB)
            for item in inline_rows
        )
        assert run.review_body is not None
        return ReviewPublication(
            head_sha=run.head_sha,
            findings=findings,
            review_body=run.review_body,
            idempotency_key=run.idempotency_key,
        )

    async def mark_review_published(self, run_id: UUID) -> None:
        """Flush completion after the provider returned; never commits itself."""
        run = await self._session.scalar(select(Run).where(Run.id == run_id).with_for_update())
        if run is None or run.state is RunState.SUCCEEDED:
            return
        await self._session.execute(
            update(Finding)
            .where(Finding.run_id == run_id, Finding.drop_reason.is_(None))
            .values(published=True)
        )
        run.state = RunState.SUCCEEDED
        run.finished_at = datetime.now(UTC)
        await self._session.flush()

    async def lock_for_publishing(self, run_id: UUID) -> PublishingGuard | None:
        """Lock the Run and read the T8 guard; the caller stores findings in the same UOW."""
        row = (
            await self._session.execute(
                select(Run, CodeChange.head_sha, Repository.review_event)
                .join(CodeChange, CodeChange.id == Run.code_change_id)
                .join(Repository, Repository.id == CodeChange.repository_id)
                .where(Run.id == run_id)
                .with_for_update(of=Run)
            )
        ).one_or_none()
        if row is None:
            return None
        run, pr_head_sha, repository_review_event = row
        return PublishingGuard(
            state=run.state.value,
            worker_id=run.worker_id,
            cancel_requested=run.cancel_requested,
            head_sha=run.head_sha,
            head_current=run.head_sha == pr_head_sha,
            repository_review_event=repository_review_event.value,
            attempt=run.attempt,
        )

    async def enter_publishing(
        self,
        run_id: UUID,
        *,
        lease_until: datetime,
        postprocess_request: dict[str, Any],
        postprocess_response: dict[str, Any],
        started_at: datetime,
        duration_ms: int,
        verify_request: dict[str, Any] | None = None,
        verify_response: dict[str, Any] | None = None,
    ) -> None:
        """Renew the publishing lease and NOTIFY in T8; flush only.

        Historical direct callers without a final result keep their verifier and
        postprocess trace in this transaction.
        """
        finalized = await self._session.get(FinalReviewResult, run_id)
        if finalized is not None:
            run = await self._session.scalar(select(Run).where(Run.id == run_id).with_for_update())
            assert run is not None and run.state is RunState.PUBLISHING
            await self._record_publish_start(run, finalized)
        if finalized is None and verify_request is not None:
            existing = await self._session.scalar(
                select(RunAction.id).where(
                    RunAction.run_id == run_id,
                    RunAction.tool == "llm.verify",
                )
            )
            if existing is None:
                await insert_run_action(
                    self._session,
                    run_id=run_id,
                    tool="llm.verify",
                    request=verify_request,
                    response=verify_response,
                    started_at=started_at,
                    duration_ms=0,
                )
        if finalized is None:
            await insert_run_action(
                self._session,
                run_id=run_id,
                tool="review.postprocess",
                request=postprocess_request,
                response=postprocess_response,
                started_at=started_at,
                duration_ms=duration_ms,
            )
        await self._session.execute(
            update(Run).where(Run.id == run_id).values(lease_until=lease_until)
        )
        await self._session.flush()
        await notify_run_state(self._session, run_id, RunState.PUBLISHING)


def _final_finding_records(processed: ProcessedReviewOutput) -> tuple[ProcessedFinding, ...]:
    return (*processed.inline, *processed.body_only, *processed.suppressed, *processed.dropped)


async def _load_context_coverage_row(session: AsyncSession, run_id: UUID) -> Any:
    """Latest ``context.build`` row containing ``coverage`` (prefers external body)."""
    # A referenced JSON null deserializes as None, like an absent body. Keep
    # that same precedence while testing key presence inside PostgreSQL, so
    # prompt-only actions never send their potentially large bodies here.
    response = case(
        (func.jsonb_typeof(RunActionResponseBody.body) == "null", RunAction.response),
        else_=func.coalesce(RunActionResponseBody.body, RunAction.response),
    )
    return (
        await session.execute(
            select(RunAction.request, RunAction.response, RunActionResponseBody.body)
            .outerjoin(
                RunActionResponseBody,
                and_(
                    RunActionResponseBody.run_id == RunAction.run_id,
                    cast(RunActionResponseBody.id, String) == RunAction.response_ref,
                ),
            )
            .where(
                RunAction.run_id == run_id,
                RunAction.tool == "context.build",
                func.jsonb_typeof(response) == "object",
                response.op("?")("coverage"),
            )
            .order_by(RunAction.index.desc())
            .limit(1)
        )
    ).one_or_none()


async def _load_prior_receipts(
    session: AsyncSession, run_id: UUID, provider: str
) -> tuple[tuple[PublishedInlineEntry, ...], tuple[PublishedBodyEntry, ...]]:
    if provider != "github":
        return (), ()
    code_change_id = await session.scalar(select(Run.code_change_id).where(Run.id == run_id))
    if code_change_id is None:
        return (), ()
    inline = await _load_prior_inline_comments(session, code_change_id)
    body = await _load_prior_body_findings(session, code_change_id)
    return inline, body


async def _load_prior_inline_comments(
    session: AsyncSession, code_change_id: UUID
) -> tuple[PublishedInlineEntry, ...]:
    """Load published inline comments for cross-run dedup, newest first (INC §3.1)."""
    rows = (
        await session.execute(
            select(
                Comment.id,
                Finding.finding_fingerprint,
                Finding.file_path,
                Finding.side,
                Finding.rule_name,
                Finding.line_start,
                Finding.line_end,
                Finding.occurrence_index,
                Finding.anchor_code_hash,
                Finding.title,
                Finding.category,
                Finding.severity,
                Comment.thread_status,
                Comment.created_at,
            )
            .select_from(Comment)
            .join(Finding, Comment.finding_id == Finding.id)
            .join(Run, Finding.run_id == Run.id)
            .where(Run.code_change_id == code_change_id)
            .order_by(Comment.created_at.desc())
        )
    ).all()
    return tuple(
        PublishedInlineEntry(
            comment_id=row.id,
            finding_fingerprint=row.finding_fingerprint,
            file_path=row.file_path,
            side=row.side.value,
            rule_name=row.rule_name,
            line_start=row.line_start,
            line_end=row.line_end,
            occurrence_index=row.occurrence_index,
            anchor_code_hash=row.anchor_code_hash,
            title=row.title,
            category=row.category.value,
            severity=row.severity.value,
            thread_status=row.thread_status,
            created_at=row.created_at,
        )
        for row in rows
    )


async def _load_prior_body_findings(
    session: AsyncSession, code_change_id: UUID
) -> tuple[PublishedBodyEntry, ...]:
    """Load body-only findings from the latest published run of the PR (INC §3.1)."""
    published_exists = (
        select(1).where(Finding.run_id == Run.id, Finding.published.is_(True)).exists()
    )
    latest_run_id = await session.scalar(
        select(Run.id)
        .where(Run.code_change_id == code_change_id, published_exists)
        .order_by(Run.finished_at.desc().nulls_last(), Run.created_at.desc())
        .limit(1)
    )
    if latest_run_id is None:
        return ()
    rows = (
        await session.scalars(
            select(Finding).where(
                Finding.run_id == latest_run_id,
                Finding.published.is_(True),
                Finding.drop_reason.is_(None),
                or_(
                    Finding.publication_action == "publish_body",
                    and_(
                        Finding.publication_action == "suppressed_duplicate",
                        Finding.linked_comment_id.is_(None),
                    ),
                ),
            )
        )
    ).all()
    return tuple(
        PublishedBodyEntry(
            finding_id=item.id,
            finding_fingerprint=item.finding_fingerprint,
            file_path=item.file_path,
            side=item.side.value,
            rule_name=item.rule_name,
            line_start=item.line_start,
            line_end=item.line_end,
            occurrence_index=item.occurrence_index,
            anchor_code_hash=item.anchor_code_hash,
            title=item.title,
            category=item.category.value,
            severity=item.severity.value,
        )
        for item in rows
    )


def _publication_action(item: ProcessedFinding) -> str:
    if item.publication_action is not None:
        return item.publication_action
    if item.bucket == "inline":
        return "publish_inline"
    if item.bucket == "body_only":
        return "publish_body"
    if item.bucket == "suppressed":
        return "suppressed_duplicate"
    return "dropped"


def _to_finding(run_id: UUID, item: ProcessedFinding) -> Finding:
    """Map new-version review anchors to the existing findings table."""
    from app.common.infrastructure.db.enums import FindingCategory, FindingSeverity, FindingSide

    return Finding(
        run_id=run_id,
        file_path=item.finding.path,
        line_start=item.finding.start_line or item.finding.line,
        line_end=item.finding.line if item.finding.start_line is not None else None,
        side=FindingSide.RIGHT,
        severity=FindingSeverity(item.finding.severity),
        confidence=Decimal(str(item.finding.confidence)),
        category=FindingCategory(item.finding.category),
        suggestion=item.finding.suggestion,
        title=item.finding.title,
        body=item.finding.body,
        rule_name=item.finding.rule_name,
        rule_link=item.rule_link,
        published=False,
        inline_comment=item.bucket == "inline",
        finding_fingerprint=item.finding_fingerprint,
        anchor_code_hash=item.anchor_code_hash,
        occurrence_index=item.occurrence_index,
        linked_comment_id=item.linked_comment_id,
        publication_action=_publication_action(item),
        drop_reason=item.drop_reason,
    )


class SqlAlchemyCancelRunUnitOfWork(SqlAlchemyUnitOfWork):
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        scope: AuthScope | None = None,
        *,
        allow_unscoped: bool = False,
    ) -> None:
        if scope is None and not allow_unscoped:
            raise ValueError(
                "SqlAlchemyCancelRunUnitOfWork requires an AuthScope unless allow_unscoped=True"
            )
        super().__init__(session_factory)
        self._scope = scope
        self._allow_unscoped = allow_unscoped

    @property
    def repository(self) -> SqlAlchemyRunRepository:
        return SqlAlchemyRunRepository(
            session=self.session, scope=self._scope, allow_unscoped=self._allow_unscoped
        )
