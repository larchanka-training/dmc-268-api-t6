"""Short transactional Run insert and notification for verified webhook triggers."""

from __future__ import annotations

import json
from datetime import datetime
from hashlib import sha256
from uuid import UUID, uuid4

from sqlalchemy import and_, func, literal_column, or_, select, union_all, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.application.title_keywords import match_title_keyword
from app.common.infrastructure.db.enums import (
    CodeChangeState,
    RunState,
    SeverityThreshold,
    WaitForCi,
)
from app.common.infrastructure.db.unit_of_work import SqlAlchemyUnitOfWork
from app.modules.integrations.bitbucket.infrastructure.models import (
    BitbucketConnection,
    BitbucketRepositoryWebhookSecret,
    BitbucketRunOrigin,
)
from app.modules.integrations.gitlab.application.request_credentials import GitLabRequestUnavailable
from app.modules.integrations.gitlab.infrastructure.models import (
    GitLabConnection,
    GitLabProjectBinding,
)
from app.modules.integrations.gitlab.infrastructure.request_credentials import (
    active_gitlab_target_metadata,
)
from app.modules.integrations.webhooks.infrastructure.models import WebhookEvent
from app.modules.repositories.infrastructure.models import (
    ProviderInstallation,
    Repository,
    RuleVersion,
)
from app.modules.reviews.application.determine_ci_eligibility import (
    CiWaitMode,
    EligibilityCandidate,
    WebhookRunIdentity,
)
from app.modules.reviews.application.project_github_pull_request import PullRequestState
from app.modules.reviews.application.try_enqueue_webhook_run import (
    UNSET,
    ActiveRunBlocker,
    CandidateMiss,
    DuplicateReason,
    PendingRunMessage,
    RunInsertCandidate,
    UnsetType,
    _consistent_identity,
)
from app.modules.reviews.infrastructure.bitbucket_eligibility_candidates import (
    read_bitbucket_eligibility_candidate,
)
from app.modules.reviews.infrastructure.bitbucket_run_origin import active_bitbucket_run_origin
from app.modules.reviews.infrastructure.gitlab_eligibility_candidates import (
    read_gitlab_eligibility_candidate,
    read_gitlab_eligibility_target,
)
from app.modules.reviews.infrastructure.models import CodeChange, PromptVersion, Run
from app.modules.reviews.infrastructure.run_origin import active_origin_condition
from app.modules.workspaces.domain.status import WorkspaceStatus
from app.modules.workspaces.infrastructure.models import Workspace


class SqlAlchemyWebhookRunStore:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_candidate(
        self, code_change_id: UUID, *, allow_unconfirmed_bitbucket: bool = False
    ) -> RunInsertCandidate | CandidateMiss:
        # A nonlocking provider route is advisory; each branch rechecks under locks.
        try:
            provider = await self._session.scalar(
                select(ProviderInstallation.provider)
                .join(Repository, Repository.provider_installation_id == ProviderInstallation.id)
                .join(CodeChange, CodeChange.repository_id == Repository.id)
                .where(CodeChange.id == code_change_id)
            )
        except Exception:
            raise GitLabRequestUnavailable() from None
        provider_ci: EligibilityCandidate | None = None
        installation: ProviderInstallation | None
        pr: CodeChange | None
        repository: Repository | None
        if provider == "gitlab":
            locked = await self._lock_gitlab(code_change_id)
            if isinstance(locked, CandidateMiss):
                return locked
            provider_ci, pr, repository, installation = locked
        elif provider == "bitbucket":
            locked = await self._lock_bitbucket(
                code_change_id, allow_unconfirmed=allow_unconfirmed_bitbucket
            )
            if isinstance(locked, CandidateMiss):
                return locked
            provider_ci, pr, repository, installation = locked
        else:
            # Installation locks precede PR/Run locks, matching retirement and OAuth apply.
            installation = await self._session.scalar(
                select(ProviderInstallation)
                .join(Repository, Repository.provider_installation_id == ProviderInstallation.id)
                .join(CodeChange, CodeChange.repository_id == Repository.id)
                .where(CodeChange.id == code_change_id)
                .with_for_update(of=ProviderInstallation, key_share=True)
                .execution_options(populate_existing=True)
            )
            pr = await self._session.scalar(
                select(CodeChange).where(CodeChange.id == code_change_id).with_for_update()
            )
            if pr is None:
                return CandidateMiss.PULL_REQUEST_GONE
            repository = await self._session.get(
                Repository, pr.repository_id, populate_existing=True
            )
            if repository is None:
                return CandidateMiss.REPOSITORY_GONE
            if (
                installation is None
                or installation.provider != "github"
                or installation.id != repository.provider_installation_id
            ):
                return CandidateMiss.MISSING_INSTALLATION
        rule_version_id = await self._session.scalar(
            select(RuleVersion.id).where(
                RuleVersion.repository_id == repository.id, RuleVersion.is_active.is_(True)
            )
        )
        if rule_version_id is None:
            return CandidateMiss.MISSING_RULES
        prompt_version_id = repository.prompt_version_id
        if prompt_version_id is None:
            prompt_version_id = await self._session.scalar(
                select(PromptVersion.id).where(
                    PromptVersion.key == "review.system", PromptVersion.is_active.is_(True)
                )
            )
        if prompt_version_id is None:
            return CandidateMiss.MISSING_PROMPT
        # The repository override applies to review.system only. A missing active row
        # leaves its pin NULL; the run is still created, as before the pins existed.
        conventions_prompt_version_id = await self._session.scalar(
            select(PromptVersion.id).where(
                PromptVersion.key == "review.conventions", PromptVersion.is_active.is_(True)
            )
        )
        verifier_prompt_version_id = await self._session.scalar(
            select(PromptVersion.id).where(
                PromptVersion.key == "review.verifier", PromptVersion.is_active.is_(True)
            )
        )
        return RunInsertCandidate(
            ci=provider_ci
            or EligibilityCandidate(
                code_change_id=pr.id,
                installation_external_id=installation.external_id,
                repository_full_name=repository.full_name,
                head_sha=pr.head_sha,
                state=PullRequestState(pr.state.value),
                repository_enabled=(
                    repository.enabled
                    and repository.installation_available
                    and installation.deleted_at is None
                ),
                ai_review_labeled=pr.ai_review_labeled,
                ai_review_labeled_at=pr.ai_review_labeled_at,
                head_first_seen_at=pr.head_first_seen_at,
                wait_for_ci=CiWaitMode(repository.wait_for_ci.value),
                identity=WebhookRunIdentity(
                    provider="github",
                    origin_provider_installation_id=installation.id,
                    workspace_id=installation.workspace_id,
                    repository_id=repository.id,
                    repository_external_id=repository.external_id,
                ),
            ),
            origin_provider_installation_id=installation.id,
            repository_id=repository.id,
            workspace_id=installation.workspace_id,
            repository_external_id=repository.external_id,
            pr_number=pr.external_number,
            base_sha=pr.base_sha,
            base_ref=pr.target_branch,
            engine=repository.default_engine.value,
            rule_version_id=rule_version_id,
            prompt_version_id=prompt_version_id,
            severity_threshold=repository.severity_threshold.value,
            max_comments=repository.max_comments,
            conventions_prompt_version_id=conventions_prompt_version_id,
            verifier_prompt_version_id=verifier_prompt_version_id,
            provider=provider if provider in {"gitlab", "bitbucket"} else "github",
        )

    async def _lock_bitbucket(
        self, code_change_id: UUID, *, allow_unconfirmed: bool = False
    ) -> tuple[EligibilityCandidate, CodeChange, Repository, ProviderInstallation] | CandidateMiss:
        preliminary = await read_bitbucket_eligibility_candidate(
            self._session, code_change_id, require_confirmed_webhook=not allow_unconfirmed
        )
        if preliminary is None or preliminary.identity is None:
            return CandidateMiss.MISSING_INSTALLATION
        identity = preliminary.identity
        levels = (
            select(Workspace.id).where(
                Workspace.id == identity.workspace_id,
                Workspace.status != WorkspaceStatus.DELETED,
            ),
            select(ProviderInstallation.id).where(
                ProviderInstallation.id == identity.origin_provider_installation_id
            ),
            select(BitbucketConnection.provider_installation_id).where(
                BitbucketConnection.provider_installation_id
                == identity.origin_provider_installation_id
            ),
            select(Repository.id).where(Repository.id == identity.repository_id),
            select(BitbucketRepositoryWebhookSecret.repository_id).where(
                BitbucketRepositoryWebhookSecret.repository_id == identity.repository_id
            ),
        )
        for statement in levels:
            if await self._session.scalar(statement.with_for_update()) is None:
                return CandidateMiss.MISSING_INSTALLATION
        pr = await self._session.scalar(
            select(CodeChange).where(CodeChange.id == code_change_id).with_for_update()
        )
        if pr is None:
            return CandidateMiss.PULL_REQUEST_GONE
        repository = await self._session.get(
            Repository, identity.repository_id, populate_existing=True
        )
        installation = await self._session.get(
            ProviderInstallation, identity.origin_provider_installation_id, populate_existing=True
        )
        candidate = await read_bitbucket_eligibility_candidate(
            self._session,
            code_change_id,
            expected_identity=identity,
            require_confirmed_webhook=not allow_unconfirmed,
        )
        if candidate is None or repository is None or installation is None:
            return CandidateMiss.MISSING_INSTALLATION
        return candidate, pr, repository, installation

    async def _lock_gitlab(
        self, code_change_id: UUID
    ) -> tuple[EligibilityCandidate, CodeChange, Repository, ProviderInstallation] | CandidateMiss:
        target = await read_gitlab_eligibility_target(self._session, code_change_id)
        if target is None:
            return CandidateMiss.MISSING_INSTALLATION
        # Same complete authority levels/order as management and projection. Never
        # change the original target to the current replacement after waiting.
        statements = (
            select(Workspace.id).where(
                Workspace.id == target.workspace_id,
                Workspace.status != WorkspaceStatus.DELETED,
            ),
            select(ProviderInstallation.id).where(
                ProviderInstallation.id == target.origin_provider_installation_id
            ),
            select(GitLabConnection.provider_installation_id).where(
                GitLabConnection.provider_installation_id == target.origin_provider_installation_id
            ),
            select(GitLabProjectBinding.repository_id).where(
                GitLabProjectBinding.provider_installation_id
                == target.origin_provider_installation_id,
                GitLabProjectBinding.project_external_id == target.project_id,
            ),
            select(Repository.id).where(Repository.id == target.repository_id),
        )
        try:
            for statement in statements:
                if await self._session.scalar(statement.with_for_update()) is None:
                    return CandidateMiss.MISSING_INSTALLATION
            pr = await self._session.scalar(
                select(CodeChange)
                .where(CodeChange.id == code_change_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if pr is None:
                return CandidateMiss.PULL_REQUEST_GONE
            repository = await self._session.scalar(
                select(Repository)
                .where(Repository.id == target.repository_id)
                .execution_options(populate_existing=True)
            )
            installation = await self._session.scalar(
                select(ProviderInstallation)
                .where(ProviderInstallation.id == target.origin_provider_installation_id)
                .execution_options(populate_existing=True)
            )
        except Exception:
            raise GitLabRequestUnavailable() from None
        # Shared metadata mapper invokes ONLY T8's borrowed same-session checkpoint.
        ci = await read_gitlab_eligibility_candidate(
            self._session, code_change_id, expected_target=target
        )
        if ci is None or installation is None or repository is None:
            return CandidateMiss.MISSING_INSTALLATION
        return ci, pr, repository, installation

    async def insert_webhook_run(
        self,
        candidate: RunInsertCandidate,
        now: datetime,
        *,
        triggered_by: str | None | UnsetType = UNSET,
    ) -> PendingRunMessage | DuplicateReason | ActiveRunBlocker:
        code_change_id = candidate.ci.code_change_id
        active = await self._session.scalar(
            select(Run).where(
                Run.code_change_id == code_change_id,
                Run.state.in_([RunState.QUEUED, RunState.RUNNING, RunState.PUBLISHING]),
            )
        )
        if active is not None:
            return ActiveRunBlocker(active.head_sha, active.cancel_requested)
        login = await self._push_author(candidate) if triggered_by is UNSET else triggered_by
        idempotency_key = sha256(
            f"webhook:{code_change_id}:{candidate.ci.head_sha}".encode()
        ).hexdigest()
        run_id = uuid4()
        inserted = await self._session.scalar(
            insert(Run)
            .values(
                id=run_id,
                code_change_id=code_change_id,
                origin_provider_installation_id=candidate.origin_provider_installation_id,
                base_sha=candidate.base_sha,
                base_ref=candidate.base_ref,
                head_sha=candidate.ci.head_sha,
                state=RunState.QUEUED,
                trigger="webhook",
                idempotency_key=idempotency_key,
                engine=candidate.engine,
                rule_version_id=candidate.rule_version_id,
                prompt_version_id=candidate.prompt_version_id,
                severity_threshold=SeverityThreshold(candidate.severity_threshold),
                max_comments=candidate.max_comments,
                conventions_prompt_version_id=candidate.conventions_prompt_version_id,
                verifier_prompt_version_id=candidate.verifier_prompt_version_id,
                attempt=0,
                available_at=now,
                cancel_requested=False,
                message_published_at=None,
                created_at=now,
                triggered_by=login,
            )
            # ``head_already_reviewed`` is inferred from any unique violation here. That is safe
            # only because the PR row lock and the active-Run pre-check above make
            # ``uq_runs_one_active_per_code_change`` unreachable: what is left to collide is
            # this head's idempotency key / ``uq_runs_webhook_code_change_head``.
            .on_conflict_do_nothing()
            .returning(Run.id)
        )
        if inserted is None:
            return DuplicateReason.HEAD_ALREADY_REVIEWED
        if candidate.provider == "bitbucket":
            identity = candidate.ci.identity
            if identity is None or identity.repository_uuid is None:
                raise ValueError("Bitbucket run identity is missing")
            assert identity.binding_generation is not None
            assert identity.credential_generation is not None
            self._session.add(
                BitbucketRunOrigin(
                    run_id=inserted,
                    workspace_id=identity.workspace_id,
                    provider_installation_id=identity.origin_provider_installation_id,
                    repository_id=identity.repository_id,
                    repository_uuid=identity.repository_uuid,
                    binding_generation=identity.binding_generation,
                    credential_generation=identity.credential_generation,
                    pr_number=candidate.pr_number,
                    head_sha=candidate.ci.head_sha,
                )
            )
            await self._session.flush()
        return PendingRunMessage.from_candidate(inserted, candidate, now)

    async def reenter_skipped_run(
        self,
        code_change_id: UUID,
        expected_head_sha: str,
        now: datetime,
        *,
        expected_installation_external_id: int | None = None,
        expected_identity: WebhookRunIdentity | None = None,
        triggered_by: str | None = None,
    ) -> PendingRunMessage | None:
        from app.modules.reviews.infrastructure.rerun_store import SqlAlchemyRerunStore

        candidate = await self.lock_candidate(code_change_id, allow_unconfirmed_bitbucket=False)
        if isinstance(candidate, CandidateMiss):
            return None
        if (
            candidate.ci.state != PullRequestState.OPEN
            or not candidate.ci.repository_enabled
            or candidate.ci.head_sha != expected_head_sha
            or not _consistent_identity(candidate, expected_identity)
            or (
                expected_installation_external_id is not None
                and candidate.ci.installation_external_id != expected_installation_external_id
            )
        ):
            return None

        # Lock existing active Runs on this PR and Runs on this head strictly after
        # Installation -> Repository -> CodeChange (same DAG order as RunGuard).
        locked_runs = tuple(
            await self._session.scalars(
                select(Run)
                .where(
                    Run.code_change_id == code_change_id,
                    or_(
                        Run.state.in_([RunState.QUEUED, RunState.RUNNING, RunState.PUBLISHING]),
                        Run.head_sha == expected_head_sha,
                    ),
                )
                .order_by(Run.id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        )
        if any(
            run.state in (RunState.QUEUED, RunState.RUNNING, RunState.PUBLISHING)
            for run in locked_runs
        ):
            return None

        head_runs = [run for run in locked_runs if run.head_sha == expected_head_sha]
        skipped_runs = [
            run
            for run in head_runs
            if run.state == RunState.SKIPPED and run.error_code == "title_keyword_matched"
        ]
        if not skipped_runs:
            return None
        latest_skipped = max(skipped_runs, key=lambda run: (run.created_at, run.id))
        if any(
            run.id != latest_skipped.id
            and (
                run.created_at > latest_skipped.created_at
                or (run.created_at == latest_skipped.created_at and run.trigger != "webhook")
            )
            for run in head_runs
        ):
            return None

        fresh = (
            await self._session.execute(
                select(
                    CodeChange.title,
                    CodeChange.ai_review_labeled,
                    Repository.skip_title_keywords,
                )
                .join(Repository, CodeChange.repository_id == Repository.id)
                .where(CodeChange.id == code_change_id)
            )
        ).one_or_none()
        if fresh is None:
            return None
        pr_title, ai_review_labeled, raw_keywords = fresh
        keywords = tuple(raw_keywords) if raw_keywords else ()
        github_override = candidate.provider == "github" and bool(ai_review_labeled)
        if not github_override and match_title_keyword(pr_title, keywords) is not None:
            return None

        # System-initiated webhook re-entry: lock_candidate already verified the installation,
        # repository, and CodeChange under FOR UPDATE locks without a portal user JWT scope.
        return await SqlAlchemyRerunStore(self._session, allow_unscoped=True).insert_rerun(
            candidate,
            code_change_id,
            now,
            triggered_by=triggered_by,
        )

    async def _push_author(self, candidate: RunInsertCandidate) -> str | None:
        if candidate.provider != "github":
            return None
        login = WebhookEvent.payload["sender"]["login"].as_string()
        received = WebhookEvent.received_at
        shared = (
            WebhookEvent.payload.is_not(None),
            WebhookEvent.installation_external_id == candidate.ci.installation_external_id,
            WebhookEvent.payload["repository"]["id"].as_string()
            == str(candidate.repository_external_id),
        )
        # Fixed paths and event predicates must stay literal: the receipt indexes
        # are partial expression indexes, including under a generic PostgreSQL plan.
        pull_head = WebhookEvent.payload.op("#>>")(
            literal_column("'{pull_request,head,sha}'::text[]")
        )
        push_after = WebhookEvent.payload.op("#>>")(literal_column("'{after}'::text[]"))
        synchronize = select(login.label("login"), received.label("received_at")).where(
            WebhookEvent.event == literal_column("'pull_request'"),
            WebhookEvent.action == literal_column("'synchronize'"),
            pull_head == candidate.ci.head_sha,
            *shared,
        )
        push = select(login.label("login"), received.label("received_at")).where(
            WebhookEvent.event == literal_column("'push'"),
            push_after == candidate.ci.head_sha,
            *shared,
        )
        receipts = union_all(synchronize, push).subquery()
        found = await self._session.scalar(
            select(receipts.c.login).order_by(receipts.c.received_at.desc()).limit(1)
        )
        return found if isinstance(found, str) else None

    async def notify_run_updated(self, run_id: UUID, workspace_id: UUID, status: str) -> None:
        payload = json.dumps(
            {"run_id": str(run_id), "workspace_id": str(workspace_id), "status": status},
            separators=(",", ":"),
        )
        await self._session.execute(select(func.pg_notify("run_updated", payload)))

    async def mark_published(self, run_id: UUID, now: datetime) -> None:
        await self._session.execute(
            update(Run)
            .where(
                Run.id == run_id,
                Run.trigger.in_(("webhook", "rerun")),
                Run.message_published_at.is_(None),
            )
            .values(message_published_at=now)
        )

    async def pending_messages(self, limit: int) -> tuple[PendingRunMessage, ...]:
        gitlab = active_gitlab_target_metadata().subquery()
        rows = (
            await self._session.execute(
                select(Run, CodeChange, Repository, ProviderInstallation)
                .join(CodeChange, Run.code_change_id == CodeChange.id)
                .join(Repository, CodeChange.repository_id == Repository.id)
                .join(
                    ProviderInstallation,
                    Run.origin_provider_installation_id == ProviderInstallation.id,
                )
                .outerjoin(
                    gitlab,
                    (gitlab.c.origin_provider_installation_id == ProviderInstallation.id)
                    & (gitlab.c.workspace_id == ProviderInstallation.workspace_id)
                    & (gitlab.c.repository_id == Repository.id)
                    & (gitlab.c.project_id == Repository.external_id),
                )
                .where(
                    active_origin_condition(),
                    Run.trigger == "webhook",
                    Run.state == RunState.QUEUED,
                    Run.message_published_at.is_(None),
                    Run.base_ref.is_not(None),
                    Run.cancel_requested.is_(False),
                    CodeChange.state == CodeChangeState.OPEN,
                    CodeChange.head_sha == Run.head_sha,
                    Repository.enabled.is_(True),
                    Repository.installation_available.is_(True),
                    or_(
                        and_(
                            ProviderInstallation.provider == "github",
                            CodeChange.ai_review_labeled.is_(True),
                        ),
                        and_(
                            ProviderInstallation.provider == "gitlab",
                            gitlab.c.origin_provider_installation_id.is_not(None),
                            Repository.wait_for_ci == WaitForCi.NEVER,
                        ),
                        and_(
                            ProviderInstallation.provider == "bitbucket",
                            active_bitbucket_run_origin(),
                            Repository.wait_for_ci == WaitForCi.NEVER,
                        ),
                    ),
                )
                .order_by(Run.created_at, Run.id)
                .limit(limit)
            )
        ).all()
        return tuple(
            PendingRunMessage(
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
                provider=installation.provider,
            )
            for run, pr, repository, installation in rows
        )


class SqlAlchemyWebhookRunUnitOfWork(SqlAlchemyUnitOfWork):
    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        super().__init__(session_factory)

    @property
    def runs(self) -> SqlAlchemyWebhookRunStore:
        return SqlAlchemyWebhookRunStore(self.session)
