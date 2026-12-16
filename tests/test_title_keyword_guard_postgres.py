"""PostgreSQL integration tests for #447 Part 2: RunGuard skip, re-entry, and races."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.integrations.bitbucket.application.eligibility import (
    DetermineBitbucketEligibility,
)
from app.modules.integrations.bitbucket.application.request_credentials import BoundBitbucketTarget
from app.modules.integrations.gitlab.application.eligibility import DetermineGitLabEligibility
from app.modules.integrations.gitlab.application.request_credentials import BoundGitLabTarget
from app.modules.integrations.webhooks.application.github_installation_dispatch import (
    GitHubDispatchEvent,
    GitHubInstallationDeliveryDispatcher,
    GitHubInstallationResolver,
    InstallationDeliveryDispatchStatus,
    InstallationOnboardingHandler,
)
from app.modules.repositories.application.onboard_repository import OnboardingResult
from app.modules.reviews.application.check_runs import (
    CheckRunTarget,
    CheckRunView,
    RunProviderCheckpoint,
)
from app.modules.reviews.application.determine_ci_eligibility import (
    CiEligibility,
    EligibilityReason,
)
from app.modules.reviews.application.handle_review_run import (
    ClaimedAttempt,
    DeliveryOutcome,
    HandleReviewRun,
)
from app.modules.reviews.application.project_bitbucket_pull_request import (
    BitbucketPullRequestCommand,
    CanonicalBitbucketPullRequest,
    ProjectBitbucketPullRequest,
)
from app.modules.reviews.application.project_github_pull_request import (
    ProjectGitHubPullRequest,
    PullRequestEvent,
    PullRequestLabelEvent,
    PullRequestState,
)
from app.modules.reviews.application.project_gitlab_merge_request import (
    CanonicalGitLabMergeRequest,
    GitLabDiffRefs,
    GitLabMergeRequestAction,
    GitLabMergeRequestCommand,
    GitLabMergeRequestState,
    HandleGitLabMergeRequest,
    ProjectGitLabMergeRequest,
)
from app.modules.reviews.application.queue_messages import StoredRunMessage, message_trigger
from app.modules.reviews.application.trigger_from_delivery import TriggerFromDelivery
from app.modules.reviews.application.try_enqueue_webhook_run import (
    EnqueueStatus,
    PendingRunMessage,
    RunPublicationKind,
    TryEnqueueWebhookRun,
)
from app.modules.reviews.infrastructure.amqp import HIGH_PRIORITY
from app.modules.reviews.infrastructure.bitbucket_eligibility_candidates import (
    SqlAlchemyBitbucketEligibilityCandidateStore,
)
from app.modules.reviews.infrastructure.bitbucket_pull_request_projection import (
    SqlAlchemyBitbucketProjectionAuthority,
    SqlAlchemyBitbucketProjectionUnitOfWork,
    SqlAlchemyBitbucketPushCandidateReader,
)
from app.modules.reviews.infrastructure.branch_selection_rule import SqlAlchemyBranchSelectionRule
from app.modules.reviews.infrastructure.github_pull_request_projection import (
    SqlAlchemyPullRequestProjectionUnitOfWork,
)
from app.modules.reviews.infrastructure.gitlab_eligibility_candidates import (
    SqlAlchemyGitLabEligibilityCandidateStore,
)
from app.modules.reviews.infrastructure.gitlab_merge_request_projection import (
    SqlAlchemyGitLabMergeRequestProjectionLock,
    SqlAlchemyGitLabMergeRequestProjectionUnitOfWork,
)
from app.modules.reviews.infrastructure.run_lifecycle_store import SqlAlchemyRunLifecycleUnitOfWork
from app.modules.reviews.infrastructure.webhook_run_targets import (
    SqlAlchemyRunTriggerUnitOfWork,
)
from app.modules.reviews.infrastructure.webhook_runs import (
    SqlAlchemyWebhookRunUnitOfWork,
)
from tests.portal_postgres import (
    HEAD,
    INSTALL_A,
    PR_NEW,
    PROMPT,
    REPO_A,
    RULE_A,
    RUN_ATTEMPTED,
    WS_A,
    Env,
    portal_schema,
)


@pytest.fixture
def title_keyword_env() -> Iterator[Env]:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip("set TEST_DATABASE_URL to run PostgreSQL integration tests")
    with portal_schema(database_url, None) as schema:
        yield schema


@dataclass
class _CheckRuns:
    views: list[tuple[CheckRunTarget, CheckRunView]] = field(default_factory=list)

    async def upsert(
        self, target: CheckRunTarget, view: CheckRunView, *, checkpoint: RunProviderCheckpoint
    ) -> None:
        self.views.append((target, view))


class _UnusedRetryQueue:
    async def publish_retry(self, message: PendingRunMessage, delay_key: str) -> None:
        raise AssertionError("RunGuard skips must not schedule retries")


@dataclass
class _RecordingPublisher:
    messages: list[PendingRunMessage] = field(default_factory=list)

    async def publish_confirmed(
        self, message: PendingRunMessage, *, kind: RunPublicationKind = RunPublicationKind.QUEUED
    ) -> None:
        self.messages.append(message)


class _RejectWebhookEligibility:
    async def execute(
        self,
        code_change_id: UUID,
        expected_head_sha: str,
        *,
        expected_installation_external_id: int | None = None,
    ) -> CiEligibility:
        return CiEligibility(
            False,
            EligibilityReason.WAITING_FOR_CI,
            head_sha=expected_head_sha,
            detail="unexpected T1 call",
        )


class _AllowLabelEligibility:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def execute(
        self,
        code_change_id: UUID,
        expected_head_sha: str,
        *,
        expected_installation_external_id: int | None = None,
    ) -> CiEligibility:
        async with SqlAlchemyWebhookRunUnitOfWork(self._sessions) as uow:
            candidate = await uow.runs.lock_candidate(code_change_id)
            assert not hasattr(candidate, "value")
            return CiEligibility(
                True,
                EligibilityReason.ELIGIBLE,
                head_sha=expected_head_sha,
                candidate=candidate.ci,
            )


class _DummyResolver(GitHubInstallationResolver):
    async def find_github_installation_id(self, installation_external_id: int) -> UUID | None:
        return None


class _DummyOnboarding(InstallationOnboardingHandler):
    async def execute(
        self, *, provider_installation_id: UUID, event: object
    ) -> tuple[OnboardingResult, ...]:
        return ()


class _NoopProjectionLock:
    def hold(self, event: object) -> _NoopProjectionLock:
        return self

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *args: object) -> None:
        return None


async def _prepare_github_pr(
    sessions: async_sessionmaker[AsyncSession],
    *,
    keywords: list[str],
    title: str,
    ai_review_labeled: bool = False,
    trigger: str = "webhook",
    run_state: str = "queued",
    attempt: int = 0,
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    async with sessions.begin() as session:
        await session.execute(
            text(
                "UPDATE repositories SET enabled=true, installation_available=true, "
                "skip_title_keywords=:keywords WHERE id=:repo"
            ),
            {"keywords": keywords, "repo": REPO_A},
        )
        await session.execute(
            text(
                "UPDATE code_changes SET state='open', title=:title, "
                "ai_review_labeled=:labeled WHERE id=:pr"
            ),
            {"title": title, "labeled": ai_review_labeled, "pr": PR_NEW},
        )
        await session.execute(
            text(
                "UPDATE runs SET state=:state, trigger=:trigger, attempt=:attempt, "
                "error_code=:error_code, error_message=:error_message WHERE id=:run"
            ),
            {
                "state": run_state,
                "trigger": trigger,
                "attempt": attempt,
                "error_code": error_code,
                "error_message": error_message,
                "run": RUN_ATTEMPTED,
            },
        )


@pytest.mark.integration
def test_title_keyword_run_guard_skips_and_reports_keyword_postgres(
    title_keyword_env: Env,
) -> None:
    async def scenario() -> None:
        engine = title_keyword_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            await _prepare_github_pr(
                sessions,
                keywords=["[WIP]", "draft"],
                title="[wip] Secret internal codename",
                ai_review_labeled=False,
                trigger="webhook",
                attempt=0,
            )
            calls: list[ClaimedAttempt] = []
            check_runs = _CheckRuns()

            async def pipeline(claimed: ClaimedAttempt) -> bool:
                calls.append(claimed)
                return True

            now = datetime.now(UTC) + timedelta(seconds=10)
            handler = HandleReviewRun(
                uow_factory=lambda: SqlAlchemyRunLifecycleUnitOfWork(sessions),
                pipeline=pipeline,
                retry_queue=_UnusedRetryQueue(),
                check_runs=check_runs,
                worker_id="w-447",
                selection=SqlAlchemyBranchSelectionRule(sessions),
                now=lambda: now,
            )
            assert await handler.execute(RUN_ATTEMPTED) is DeliveryOutcome.ACK
            assert calls == []

            async with sessions() as session:
                row = (
                    await session.execute(
                        text(
                            "SELECT state, attempt, error_code, error_message "
                            "FROM runs WHERE id=:run"
                        ),
                        {"run": RUN_ATTEMPTED},
                    )
                ).one()
            assert tuple(row) == ("skipped", 0, "title_keyword_matched", "[WIP]")

            async with SqlAlchemyRunLifecycleUnitOfWork(sessions) as uow:
                report = await uow.runs.check_run_report(RUN_ATTEMPTED)
            assert report is not None
            assert report.error_code == "title_keyword_matched"
            assert report.error_detail == "[WIP]"

            assert len(check_runs.views) == 1
            _, view = check_runs.views[0]
            assert view.status == "completed"
            assert view.conclusion == "skipped"
            assert view.summary == (
                "В заголовке PR найдено слово `[WIP]` из настроек репозитория, ревью пропущено. "
                "Чтобы запустить ревью, уберите его из заголовка или перезапустите ревью в портале."
            )
            assert "Secret internal codename" not in view.summary

            # Manual rerun Run is NOT skipped by title_keyword_matched even on the same title.
            rerun_id = uuid4()
            async with sessions.begin() as session:
                await session.execute(
                    text(
                        "INSERT INTO runs (id, code_change_id, base_sha, base_ref, head_sha, "
                        "state, trigger, idempotency_key, engine, rule_version_id, "
                        "prompt_version_id, available_at, attempt, created_at, "
                        "origin_provider_installation_id) "
                        "VALUES (:id, :pr, :base, 'main', :head, 'queued', 'rerun', :key, "
                        "'fast', :rule, :prompt, :now, 0, :now, :origin)"
                    ),
                    {
                        "id": rerun_id,
                        "pr": PR_NEW,
                        "base": "b" * 40,
                        "head": HEAD,
                        "key": "rerun:" + str(rerun_id),
                        "rule": RULE_A,
                        "prompt": PROMPT,
                        "now": now,
                        "origin": INSTALL_A,
                    },
                )
            assert await handler.execute(rerun_id) is DeliveryOutcome.ACK
            assert len(calls) == 1
            assert calls[0].run_id == rerun_id
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_title_keyword_github_reentry_edited_labeled_reopened_postgres(
    title_keyword_env: Env,
) -> None:
    async def scenario() -> None:
        engine = title_keyword_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        publisher = _RecordingPublisher()
        now = datetime.now(UTC) + timedelta(seconds=30)

        def _make_dispatcher() -> GitHubInstallationDeliveryDispatcher:
            enqueuer = TryEnqueueWebhookRun(
                eligibility=_RejectWebhookEligibility(),
                uow_factory=lambda: SqlAlchemyWebhookRunUnitOfWork(sessions),
                publisher=publisher,
                now=lambda: now,
            )
            trigger = TriggerFromDelivery(
                enqueuer=enqueuer,
                uow_factory=lambda: SqlAlchemyRunTriggerUnitOfWork(sessions),
            )
            projector = ProjectGitHubPullRequest(
                uow_factory=lambda: SqlAlchemyPullRequestProjectionUnitOfWork(sessions),
                bot_login="ai-review[bot]",
                now=lambda: now,
            )
            return GitHubInstallationDeliveryDispatcher(
                resolver=_DummyResolver(),
                onboarding=_DummyOnboarding(),
                pull_request_projector=projector,
                run_trigger=trigger,
            )

        try:
            # 1) GitHub edited: removing keyword creates rerun with sender_login & priority 9.
            await _prepare_github_pr(
                sessions,
                keywords=["wip"],
                title="[WIP] Implement auth",
                run_state="skipped",
                attempt=0,
                error_code="title_keyword_matched",
                error_message="wip",
            )
            edited = PullRequestEvent(
                installation_external_id=17,
                repository_external_id=101,
                action="edited",
                external_id=903,
                number=3,
                title="Implement auth",
                description=None,
                author_login="octocat",
                web_url="https://github.test/pull/3",
                source_branch="feature",
                target_branch="main",
                base_sha="b" * 40,
                head_sha=HEAD,
                state=PullRequestState.OPEN,
                provider_updated_at=now,
                sender_login="pr-editor",
            )
            res = await _make_dispatcher().execute(
                GitHubDispatchEvent(delivery_id="gh-edit-1", value=edited)
            )
            assert res.status == InstallationDeliveryDispatchStatus.PROJECTED_PR
            assert len(publisher.messages) == 1
            msg = publisher.messages[0]
            assert isinstance(msg, StoredRunMessage)
            assert msg.trigger == "rerun"
            assert message_trigger(msg) == "rerun"
            assert HIGH_PRIORITY == 9

            async with sessions() as session:
                rerun_row = (
                    await session.execute(
                        text(
                            "SELECT trigger, state, triggered_by, message_published_at "
                            "FROM runs WHERE id=:id"
                        ),
                        {"id": msg.run_id},
                    )
                ).one()
            assert rerun_row[0] == "rerun"
            assert rerun_row[1] == "queued"
            assert rerun_row[2] == "pr-editor"
            assert rerun_row[3] is not None

            # Redelivering edited while rerun is active (or after rerun completed) is idempotent.
            res_dup = await _make_dispatcher().execute(
                GitHubDispatchEvent(delivery_id="gh-edit-2", value=edited)
            )
            assert res_dup.status == InstallationDeliveryDispatchStatus.PROJECTED_PR
            assert len(publisher.messages) == 1

            # 2) GitHub labeled ai-review overrides matching title keyword and creates rerun.
            await _prepare_github_pr(
                sessions,
                keywords=["wip"],
                title="[WIP] Still needs review",
                ai_review_labeled=False,
                run_state="skipped",
                attempt=0,
                error_code="title_keyword_matched",
                error_message="wip",
            )
            async with sessions.begin() as session:
                await session.execute(text("DELETE FROM runs WHERE id=:id"), {"id": msg.run_id})
            async with sessions.begin() as session:
                await session.execute(
                    text("UPDATE code_changes SET ai_review_labeled=true WHERE id=:pr"),
                    {"pr": PR_NEW},
                )
            label_enqueuer = TryEnqueueWebhookRun(
                eligibility=_AllowLabelEligibility(sessions),
                uow_factory=lambda: SqlAlchemyWebhookRunUnitOfWork(sessions),
                publisher=publisher,
                now=lambda: now + timedelta(seconds=5),
            )
            label_trigger = TriggerFromDelivery(
                enqueuer=label_enqueuer,
                uow_factory=lambda: SqlAlchemyRunTriggerUnitOfWork(sessions),
            )
            label_event = PullRequestLabelEvent(
                label_name="ai-review",
                pull_request=PullRequestEvent(
                    installation_external_id=17,
                    repository_external_id=101,
                    action="labeled",
                    external_id=903,
                    number=3,
                    title="[WIP] Still needs review",
                    description=None,
                    author_login="octocat",
                    web_url="https://github.test/pull/3",
                    source_branch="feature",
                    target_branch="main",
                    base_sha="b" * 40,
                    head_sha=HEAD,
                    state=PullRequestState.OPEN,
                    provider_updated_at=now + timedelta(seconds=5),
                    sender_login="label-triager",
                ),
            )
            label_outcome = await label_trigger.on_label(label_event)
            assert "enqueued" in label_outcome.detail
            assert len(publisher.messages) == 2
            label_msg = publisher.messages[1]
            assert isinstance(label_msg, StoredRunMessage)
            assert label_msg.trigger == "rerun"

            # Verify RunGuard claims the ai-review overridden rerun cleanly.
            pipeline_runs: list[UUID] = []

            async def _run_pipeline(claimed: ClaimedAttempt) -> bool:
                pipeline_runs.append(claimed.run_id)
                return True

            worker = HandleReviewRun(
                uow_factory=lambda: SqlAlchemyRunLifecycleUnitOfWork(sessions),
                pipeline=_run_pipeline,
                retry_queue=_UnusedRetryQueue(),
                check_runs=_CheckRuns(),
                worker_id="w-447",
                selection=SqlAlchemyBranchSelectionRule(sessions),
                now=lambda: now + timedelta(seconds=6),
            )
            await worker.execute(label_msg.run_id)
            assert pipeline_runs == [label_msg.run_id]

            # 3) Title edited while closed -> no rerun; reopen later -> creates rerun.
            async with sessions.begin() as session:
                await session.execute(
                    text("DELETE FROM runs WHERE id=:id"), {"id": label_msg.run_id}
                )
            await _prepare_github_pr(
                sessions,
                keywords=["wip"],
                title="[WIP] Closed draft",
                ai_review_labeled=False,
                run_state="skipped",
                attempt=0,
                error_code="title_keyword_matched",
                error_message="wip",
            )
            async with sessions.begin() as session:
                await session.execute(
                    text("UPDATE code_changes SET state='closed' WHERE id=:pr"), {"pr": PR_NEW}
                )
            closed_edit = PullRequestEvent(
                installation_external_id=17,
                repository_external_id=101,
                action="edited",
                external_id=903,
                number=3,
                title="Ready after close",
                description=None,
                author_login="octocat",
                web_url="https://github.test/pull/3",
                source_branch="feature",
                target_branch="main",
                base_sha="b" * 40,
                head_sha=HEAD,
                state=PullRequestState.CLOSED,
                provider_updated_at=now + timedelta(seconds=10),
                sender_login="closer",
            )
            await _make_dispatcher().execute(
                GitHubDispatchEvent(delivery_id="gh-edit-closed", value=closed_edit)
            )
            assert len(publisher.messages) == 2

            reopen_event = PullRequestEvent(
                installation_external_id=17,
                repository_external_id=101,
                action="reopened",
                external_id=903,
                number=3,
                title="Ready after close",
                description=None,
                author_login="octocat",
                web_url="https://github.test/pull/3",
                source_branch="feature",
                target_branch="main",
                base_sha="b" * 40,
                head_sha=HEAD,
                state=PullRequestState.OPEN,
                provider_updated_at=now + timedelta(seconds=15),
                sender_login="reopener",
            )
            reopen_res = await _make_dispatcher().execute(
                GitHubDispatchEvent(delivery_id="gh-reopen", value=reopen_event)
            )
            assert reopen_res.status == InstallationDeliveryDispatchStatus.PROJECTED_PR
            assert len(publisher.messages) == 3
            reopen_msg = publisher.messages[2]
            assert isinstance(reopen_msg, StoredRunMessage)
            assert reopen_msg.trigger == "rerun"
            async with sessions() as session:
                triggered_by = await session.scalar(
                    text("SELECT triggered_by FROM runs WHERE id=:id"), {"id": reopen_msg.run_id}
                )
            assert triggered_by == "reopener"

            # 4) Retry after clean-title projection committed while rerun Run is not yet created
            #    keeps the same updated_at and still creates one rerun Run (AC10).
            async with sessions.begin() as session:
                await session.execute(
                    text("DELETE FROM runs WHERE id=:id"), {"id": reopen_msg.run_id}
                )
            retry_updated_at = now + timedelta(seconds=20)
            await _prepare_github_pr(
                sessions,
                keywords=["wip"],
                title="[WIP] Retry draft",
                ai_review_labeled=False,
                run_state="skipped",
                attempt=0,
                error_code="title_keyword_matched",
                error_message="wip",
            )
            async with sessions.begin() as session:
                await session.execute(
                    text(
                        "UPDATE code_changes SET title='Ready on retry', "
                        "provider_updated_at=:updated_at WHERE id=:pr"
                    ),
                    {"pr": PR_NEW, "updated_at": retry_updated_at},
                )
            retry_edit = PullRequestEvent(
                installation_external_id=17,
                repository_external_id=101,
                action="edited",
                external_id=903,
                number=3,
                title="Ready on retry",
                description=None,
                author_login="octocat",
                web_url="https://github.test/pull/3",
                source_branch="feature",
                target_branch="main",
                base_sha="b" * 40,
                head_sha=HEAD,
                state=PullRequestState.OPEN,
                provider_updated_at=retry_updated_at,
                sender_login="retry-editor",
            )
            retry_res = await _make_dispatcher().execute(
                GitHubDispatchEvent(delivery_id="gh-edit-retry-projected", value=retry_edit)
            )
            assert retry_res.status == InstallationDeliveryDispatchStatus.PROJECTED_PR
            assert len(publisher.messages) == 4
            retry_msg = publisher.messages[3]
            assert isinstance(retry_msg, StoredRunMessage)
            assert retry_msg.trigger == "rerun"
            async with sessions() as session:
                retry_actor = await session.scalar(
                    text("SELECT triggered_by FROM runs WHERE id=:id"), {"id": retry_msg.run_id}
                )
            assert retry_actor == "retry-editor"
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_title_keyword_gitlab_and_bitbucket_reentry_postgres(title_keyword_env: Env) -> None:
    async def scenario() -> None:
        engine = title_keyword_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        now = datetime.now(UTC)
        publisher = _RecordingPublisher()
        try:
            # --- GitLab setup ---
            gl_install = uuid4()
            gl_repo = uuid4()
            gl_rule = uuid4()
            gl_pr = uuid4()
            gl_skipped_run = uuid4()
            async with sessions.begin() as session:
                await session.execute(
                    text(
                        "INSERT INTO provider_installations "
                        "(id, workspace_id, provider, external_id, metadata) "
                        "VALUES (:id, :ws, 'gitlab', 777, '{}'::jsonb)"
                    ),
                    {"id": gl_install, "ws": WS_A},
                )
                await session.execute(
                    text(
                        "INSERT INTO gitlab_connections "
                        "(provider_installation_id, workspace_id, instance_origin, "
                        "token_ciphertext, credential_key_id, webhook_secret_digest, "
                        "intake_enabled, credential_generation) "
                        "VALUES (:inst, :ws, 'https://gitlab.example', :tok, 'k1', :digest, "
                        "true, 1)"
                    ),
                    {"inst": gl_install, "ws": WS_A, "tok": b"enc", "digest": "0" * 64},
                )
                await session.execute(
                    text(
                        "INSERT INTO repositories "
                        "(id, provider_installation_id, external_id, full_name, default_branch, "
                        "web_url, enabled, installation_available, wait_for_ci, "
                        "skip_title_keywords) "
                        "VALUES (:id, :inst, 7001, 'group/gl', 'main', "
                        "'https://gitlab.example/group/gl', true, true, 'never', :keywords)"
                    ),
                    {"id": gl_repo, "inst": gl_install, "keywords": ["draft"]},
                )
                await session.execute(
                    text(
                        "INSERT INTO gitlab_project_bindings "
                        "(repository_id, provider_installation_id, instance_origin, "
                        "project_external_id) "
                        "VALUES (:repo, :inst, 'https://gitlab.example', 7001)"
                    ),
                    {"repo": gl_repo, "inst": gl_install},
                )
                await session.execute(
                    text(
                        "INSERT INTO rule_versions "
                        "(id, repository_id, version, rules, checksum, is_active) "
                        "VALUES (:id, :repo, 1, '[]'::jsonb, :checksum, true)"
                    ),
                    {"id": gl_rule, "repo": gl_repo, "checksum": "1" * 64},
                )
                await session.execute(
                    text(
                        "INSERT INTO code_changes "
                        "(id, repository_id, external_id, external_number, title, author_login, "
                        "source_branch, target_branch, base_sha, head_sha, state, web_url, "
                        "provider_updated_at) "
                        "VALUES (:id, :repo, 888, 12, 'Draft: clean me', 'gl-author', "
                        "'feat', 'main', :base, :head, 'open', "
                        "'https://gitlab.example/group/gl/-/merge_requests/12', :now)"
                    ),
                    {"id": gl_pr, "repo": gl_repo, "base": "b" * 40, "head": HEAD, "now": now},
                )
                await session.execute(
                    text(
                        "INSERT INTO runs "
                        "(id, code_change_id, base_sha, base_ref, head_sha, state, trigger, "
                        "idempotency_key, engine, rule_version_id, prompt_version_id, attempt, "
                        "available_at, created_at, error_code, error_message, "
                        "origin_provider_installation_id) "
                        "VALUES (:id, :pr, :base, 'main', :head, 'skipped', 'webhook', :key, "
                        "'fast', :rule, :prompt, 0, :now, :now, 'title_keyword_matched', "
                        "'draft', :inst)"
                    ),
                    {
                        "id": gl_skipped_run,
                        "pr": gl_pr,
                        "base": "b" * 40,
                        "head": HEAD,
                        "key": sha256(f"webhook:{gl_pr}:{HEAD}".encode()).hexdigest(),
                        "rule": gl_rule,
                        "prompt": PROMPT,
                        "now": now,
                        "inst": gl_install,
                    },
                )

            gl_target = BoundGitLabTarget(
                gl_install, WS_A, gl_repo, "https://gitlab.example", 7001, 1
            )

            class _GlAuthority:
                async def resolve_target(self, identity: object) -> BoundGitLabTarget:
                    return gl_target

                async def checkpoint(self, target: BoundGitLabTarget) -> None:
                    return None

            class _GlCurrentProvider:
                state = GitLabMergeRequestState.OPENED
                title = "Ready: clean now"
                updated_at = now + timedelta(seconds=10)

                async def get_current(
                    self,
                    command: GitLabMergeRequestCommand,
                    *,
                    target: BoundGitLabTarget,
                    checkpoint: object,
                ) -> CanonicalGitLabMergeRequest:
                    return CanonicalGitLabMergeRequest(
                        target=target,
                        external_id=888,
                        project_id=7001,
                        iid=12,
                        target_project_id=7001,
                        source_project_id=7001,
                        state=self.state,
                        title=self.title,
                        description=None,
                        author_login="gl-author",
                        web_url="https://gitlab.example/group/gl/-/merge_requests/12",
                        source_branch="feat",
                        target_branch="main",
                        provider_updated_at=self.updated_at,
                        diff_refs=GitLabDiffRefs(HEAD, "b" * 40, "a" * 40),
                    )

            gl_provider = _GlCurrentProvider()
            gl_proj_lock = SqlAlchemyGitLabMergeRequestProjectionLock(
                title_keyword_env.database_url,
                connect_args={"options": f"-csearch_path={title_keyword_env.schema}"},
            )
            try:
                gl_projector = ProjectGitLabMergeRequest(
                    authority=_GlAuthority(),
                    current_provider=gl_provider,
                    projection_lock=gl_proj_lock,
                    uow_factory=lambda: SqlAlchemyGitLabMergeRequestProjectionUnitOfWork(sessions),
                    now=lambda: now + timedelta(seconds=10),
                )
                gl_enqueuer = TryEnqueueWebhookRun(
                    eligibility=DetermineGitLabEligibility(
                        candidates=SqlAlchemyGitLabEligibilityCandidateStore(sessions),
                    ),
                    uow_factory=lambda: SqlAlchemyWebhookRunUnitOfWork(sessions),
                    publisher=publisher,
                    now=lambda: now + timedelta(seconds=10),
                )
                gl_handler = HandleGitLabMergeRequest(projector=gl_projector, enqueuer=gl_enqueuer)
                gl_result = await gl_handler.execute(
                    GitLabMergeRequestCommand(
                        gl_install,
                        7001,
                        888,
                        12,
                        GitLabMergeRequestAction.UPDATE,
                        actor_login="gl-editor",
                    )
                )

                assert gl_result.enqueue is not None
                assert gl_result.enqueue.status == EnqueueStatus.ENQUEUED
                assert len(publisher.messages) == 1
                gl_msg = publisher.messages[0]
                assert isinstance(gl_msg, StoredRunMessage)
                assert gl_msg.trigger == "rerun"
                assert gl_msg.provider == "gitlab"
                assert message_trigger(gl_msg) == "rerun"
                async with sessions() as session:
                    gl_triggered = await session.scalar(
                        text("SELECT triggered_by FROM runs WHERE id=:id"), {"id": gl_msg.run_id}
                    )
                assert gl_triggered == "gl-editor"

                # GitLab closed MR with clean title -> UPDATE does not enqueue;
                # REOPEN creates rerun (AC9/AC10).
                async with sessions.begin() as session:
                    await session.execute(
                        text("DELETE FROM runs WHERE id=:id"), {"id": gl_msg.run_id}
                    )
                    await session.execute(
                        text(
                            "UPDATE code_changes SET title='Draft: closed', state='closed', "
                            "provider_updated_at=:updated_at WHERE id=:pr"
                        ),
                        {"pr": gl_pr, "updated_at": now + timedelta(seconds=15)},
                    )
                gl_provider.state = GitLabMergeRequestState.CLOSED
                gl_provider.title = "Ready: cleaned while closed"
                gl_provider.updated_at = now + timedelta(seconds=20)
                gl_closed_res = await gl_handler.execute(
                    GitLabMergeRequestCommand(
                        gl_install,
                        7001,
                        888,
                        12,
                        GitLabMergeRequestAction.UPDATE,
                        actor_login="gl-closer",
                    )
                )
                assert gl_closed_res.enqueue is None
                assert len(publisher.messages) == 1

                gl_provider.state = GitLabMergeRequestState.OPENED
                gl_provider.title = "Ready: cleaned while closed"
                gl_provider.updated_at = now + timedelta(seconds=25)
                gl_reopen_res = await gl_handler.execute(
                    GitLabMergeRequestCommand(
                        gl_install,
                        7001,
                        888,
                        12,
                        GitLabMergeRequestAction.REOPEN,
                        actor_login="gl-reopener",
                    )
                )
                assert gl_reopen_res.enqueue is not None
                assert gl_reopen_res.enqueue.status == EnqueueStatus.ENQUEUED
                assert len(publisher.messages) == 2
                gl_reopen_msg = publisher.messages[1]
                assert isinstance(gl_reopen_msg, StoredRunMessage)
                assert gl_reopen_msg.trigger == "rerun"
                assert gl_reopen_msg.provider == "gitlab"
                async with sessions() as session:
                    gl_reopen_actor = await session.scalar(
                        text("SELECT triggered_by FROM runs WHERE id=:id"),
                        {"id": gl_reopen_msg.run_id},
                    )
                assert gl_reopen_actor == "gl-reopener"
            finally:
                await gl_proj_lock.aclose()

            # --- Bitbucket setup ---
            bb_install = uuid4()
            bb_remote_ws = uuid4()
            bb_remote_repo = uuid4()
            bb_repo = uuid4()
            bb_rule = uuid4()
            bb_pr = uuid4()
            bb_skipped_run = uuid4()
            async with sessions.begin() as session:
                await session.execute(
                    text(
                        "INSERT INTO provider_installations "
                        "(id, workspace_id, provider, external_id, metadata) "
                        "VALUES (:id, :ws, 'bitbucket', 888, '{}'::jsonb)"
                    ),
                    {"id": bb_install, "ws": WS_A},
                )
                await session.execute(
                    text(
                        "INSERT INTO bitbucket_installation_identities "
                        "(provider_installation_id, workspace_id, bitbucket_workspace_uuid) "
                        "VALUES (:inst, :ws, :bb_ws)"
                    ),
                    {"inst": bb_install, "ws": WS_A, "bb_ws": bb_remote_ws},
                )
                await session.execute(
                    text(
                        "INSERT INTO bitbucket_connections "
                        "(provider_installation_id, workspace_id, token_ciphertext, token_key_id, "
                        "intake_enabled, credential_generation) "
                        "VALUES (:inst, :ws, :tok, 'k1', true, 2)"
                    ),
                    {"inst": bb_install, "ws": WS_A, "tok": b"enc"},
                )
                await session.execute(
                    text(
                        "INSERT INTO repositories "
                        "(id, provider_installation_id, external_id, full_name, default_branch, "
                        "web_url, enabled, installation_available, wait_for_ci, "
                        "skip_title_keywords) "
                        "VALUES (:id, :inst, 8001, 'team/bb', 'main', "
                        "'https://bitbucket.org/team/bb', true, true, 'never', :keywords)"
                    ),
                    {"id": bb_repo, "inst": bb_install, "keywords": ["wip"]},
                )
                await session.execute(
                    text(
                        "INSERT INTO bitbucket_repository_identities "
                        "(repository_id, provider_installation_id, workspace_id, "
                        "repository_external_id, repository_uuid) "
                        "VALUES (:repo, :inst, :ws, 8001, :bb_repo)"
                    ),
                    {
                        "repo": bb_repo,
                        "inst": bb_install,
                        "ws": WS_A,
                        "bb_repo": bb_remote_repo,
                    },
                )
                await session.execute(
                    text(
                        "INSERT INTO bitbucket_repository_webhook_secrets "
                        "(repository_id, secret_ciphertext, secret_key_id, "
                        "binding_generation, generation, confirmed_at) "
                        "VALUES (:repo, :sec, 'k1', 3, 4, :now)"
                    ),
                    {"repo": bb_repo, "sec": b"sec", "now": now},
                )
                await session.execute(
                    text(
                        "INSERT INTO rule_versions "
                        "(id, repository_id, version, rules, checksum, is_active) "
                        "VALUES (:id, :repo, 1, '[]'::jsonb, :checksum, true)"
                    ),
                    {"id": bb_rule, "repo": bb_repo, "checksum": "2" * 64},
                )
                await session.execute(
                    text(
                        "INSERT INTO code_changes "
                        "(id, repository_id, external_id, external_number, title, author_login, "
                        "source_branch, target_branch, base_sha, head_sha, state, web_url, "
                        "provider_updated_at) "
                        "VALUES (:id, :repo, 5, 5, '[WIP] Bitbucket PR', 'bb-author', "
                        "'feat', 'main', :base, :head, 'open', "
                        "'https://bitbucket.org/team/bb/pull-requests/5', :now)"
                    ),
                    {"id": bb_pr, "repo": bb_repo, "base": "b" * 40, "head": HEAD, "now": now},
                )
                await session.execute(
                    text(
                        "INSERT INTO runs "
                        "(id, code_change_id, base_sha, base_ref, head_sha, state, trigger, "
                        "idempotency_key, engine, rule_version_id, prompt_version_id, attempt, "
                        "available_at, created_at, error_code, error_message, "
                        "origin_provider_installation_id) "
                        "VALUES (:id, :pr, :base, 'main', :head, 'skipped', 'webhook', :key, "
                        "'fast', :rule, :prompt, 0, :now, :now, 'title_keyword_matched', "
                        "'wip', :inst)"
                    ),
                    {
                        "id": bb_skipped_run,
                        "pr": bb_pr,
                        "base": "b" * 40,
                        "head": HEAD,
                        "key": sha256(f"webhook:{bb_pr}:{HEAD}".encode()).hexdigest(),
                        "rule": bb_rule,
                        "prompt": PROMPT,
                        "now": now,
                        "inst": bb_install,
                    },
                )

            class _BbCurrent:
                async def get_current(
                    self, target: BoundBitbucketTarget, number: int
                ) -> CanonicalBitbucketPullRequest:
                    return CanonicalBitbucketPullRequest(
                        repository_uuid=bb_remote_repo,
                        number=5,
                        state="open",
                        title="Ready Bitbucket PR",
                        description=None,
                        author_login="bb-author",
                        source_branch="feat",
                        target_branch="main",
                        base_sha="b" * 40,
                        head_sha=HEAD,
                        provider_updated_at=now + timedelta(seconds=10),
                        web_url="https://bitbucket.org/team/bb/pull-requests/5",
                    )

            bb_enqueuer = TryEnqueueWebhookRun(
                eligibility=DetermineBitbucketEligibility(
                    candidates=SqlAlchemyBitbucketEligibilityCandidateStore(sessions),
                ),
                uow_factory=lambda: SqlAlchemyWebhookRunUnitOfWork(sessions),
                publisher=publisher,
                now=lambda: now + timedelta(seconds=10),
            )
            bb_projector = ProjectBitbucketPullRequest(
                authority=SqlAlchemyBitbucketProjectionAuthority(sessions),
                current=_BbCurrent(),
                uow_factory=lambda: SqlAlchemyBitbucketProjectionUnitOfWork(sessions),
                push_candidates=SqlAlchemyBitbucketPushCandidateReader(sessions),
                enqueuer=bb_enqueuer,
            )
            bb_outcome = await bb_projector.execute(
                BitbucketPullRequestCommand(
                    bb_install,
                    bb_repo,
                    bb_remote_repo,
                    5,
                    3,
                    4,
                    actor_login="bb-editor",
                )
            )
            assert bb_outcome.enqueue is not None
            assert bb_outcome.enqueue.status == EnqueueStatus.ENQUEUED
            assert len(publisher.messages) == 3
            bb_msg = publisher.messages[2]
            assert isinstance(bb_msg, StoredRunMessage)
            assert bb_msg.trigger == "rerun"
            assert bb_msg.provider == "bitbucket"
            assert message_trigger(bb_msg) == "rerun"
            async with sessions() as session:
                bb_row = (
                    await session.execute(
                        text(
                            "SELECT r.triggered_by, o.run_id FROM runs r "
                            "LEFT JOIN bitbucket_run_origins o ON o.run_id = r.id "
                            "WHERE r.id=:id"
                        ),
                        {"id": bb_msg.run_id},
                    )
                ).one()
            assert bb_row == ("bb-editor", bb_msg.run_id)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_title_keyword_reentry_negative_cases_postgres(title_keyword_env: Env) -> None:
    async def scenario() -> None:
        engine = title_keyword_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        now = datetime.now(UTC)
        try:

            async def _attempt_reenter() -> object:
                async with SqlAlchemyWebhookRunUnitOfWork(sessions) as uow:
                    res = await uow.runs.reenter_skipped_run(
                        PR_NEW, HEAD, now, triggered_by="tester"
                    )
                    if res is not None:
                        await uow.commit()
                    return res

            # 1) Title still matches keyword without ai-review label -> None.
            await _prepare_github_pr(
                sessions,
                keywords=["wip"],
                title="Still [WIP] title",
                ai_review_labeled=False,
                run_state="skipped",
                error_code="title_keyword_matched",
                error_message="wip",
            )
            assert await _attempt_reenter() is None

            # 2) Clean title but skipped for rule_not_matched -> None.
            await _prepare_github_pr(
                sessions,
                keywords=["wip"],
                title="Clean title",
                run_state="skipped",
                error_code="rule_not_matched",
                error_message=None,
            )
            assert await _attempt_reenter() is None

            # 3) Clean title, skipped for title_keyword_matched, but repository disabled -> None.
            await _prepare_github_pr(
                sessions,
                keywords=["wip"],
                title="Clean title",
                run_state="skipped",
                error_code="title_keyword_matched",
                error_message="wip",
            )
            async with sessions.begin() as session:
                await session.execute(
                    text("UPDATE repositories SET enabled=false WHERE id=:repo"), {"repo": REPO_A}
                )
            assert await _attempt_reenter() is None

            # 4) Enabled again, installation_available=false -> None.
            async with sessions.begin() as session:
                await session.execute(
                    text(
                        "UPDATE repositories SET enabled=true, installation_available=false "
                        "WHERE id=:repo"
                    ),
                    {"repo": REPO_A},
                )
            assert await _attempt_reenter() is None

            # 5) Another active run on another head blocks re-entry -> None.
            async with sessions.begin() as session:
                await session.execute(
                    text(
                        "UPDATE repositories SET enabled=true, installation_available=true "
                        "WHERE id=:repo"
                    ),
                    {"repo": REPO_A},
                )
            other_run = uuid4()
            async with sessions.begin() as session:
                await session.execute(
                    text(
                        "INSERT INTO runs (id, code_change_id, base_sha, base_ref, head_sha, "
                        "state, trigger, idempotency_key, engine, rule_version_id, "
                        "prompt_version_id, attempt, available_at, created_at, "
                        "origin_provider_installation_id) "
                        "VALUES (:id, :pr, :base, 'main', :head, 'running', 'webhook', :key, "
                        "'fast', :rule, :prompt, 1, :now, :now, :inst)"
                    ),
                    {
                        "id": other_run,
                        "pr": PR_NEW,
                        "base": "b" * 40,
                        "head": "f" * 40,
                        "key": "other:" + str(other_run),
                        "rule": RULE_A,
                        "prompt": PROMPT,
                        "now": now + timedelta(seconds=1),
                        "inst": INSTALL_A,
                    },
                )
            assert await _attempt_reenter() is None

            # 6) Prior post-skip rerun on same head (even with identical timestamp) -> None.
            async with sessions.begin() as session:
                await session.execute(
                    text(
                        "UPDATE runs SET head_sha=:head, state='succeeded', trigger='rerun', "
                        "created_at=(SELECT created_at FROM runs WHERE id=:orig) "
                        "WHERE id=:other"
                    ),
                    {"head": HEAD, "orig": RUN_ATTEMPTED, "other": other_run},
                )
            assert await _attempt_reenter() is None
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_title_keyword_concurrency_both_orders_postgres(title_keyword_env: Env) -> None:
    async def scenario() -> None:
        engine = title_keyword_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            # --- Order 1: Claim locks Run while [WIP]; edit commits & reenter waits on Run lock ---
            await _prepare_github_pr(
                sessions,
                keywords=["wip"],
                title="[WIP] Racing PR",
                ai_review_labeled=False,
                trigger="webhook",
                run_state="queued",
                attempt=0,
            )
            claim_locked = asyncio.Event()
            release_claim = asyncio.Event()

            async def claim_first() -> None:
                async with SqlAlchemyRunLifecycleUnitOfWork(sessions) as uow:
                    snapshot = await uow.runs.lock_for_claim(RUN_ATTEMPTED)
                    assert snapshot is not None
                    claim_locked.set()
                    await release_claim.wait()
                    decision = HandleReviewRun._guard(snapshot, True)
                    assert decision == ("skipped", "title_keyword_matched", "wip")
                    await uow.runs.finish(
                        RUN_ATTEMPTED,
                        from_state="queued",
                        worker_id=None,
                        state="skipped",
                        error_code="title_keyword_matched",
                        error_message="wip",
                        now=datetime.now(UTC),
                    )
                    await uow.commit()

            reenter_done: list[object] = []

            async def edit_and_reenter() -> None:
                await claim_locked.wait()
                async with sessions.begin() as session:
                    await session.execute(
                        text("UPDATE code_changes SET title='Clean after edit' WHERE id=:pr"),
                        {"pr": PR_NEW},
                    )
                async with SqlAlchemyWebhookRunUnitOfWork(sessions) as uow:
                    # Releases claim right before attempting Run lock or shortly after entering;
                    # schedule release slightly later so reenter blocks on FOR UPDATE OF runs.
                    asyncio.get_running_loop().call_later(0.15, release_claim.set)
                    msg = await uow.runs.reenter_skipped_run(
                        PR_NEW,
                        HEAD,
                        datetime.now(UTC),
                        expected_installation_external_id=17,
                        triggered_by="racer",
                    )
                    reenter_done.append(msg)
                    if msg is not None:
                        await uow.commit()

            await asyncio.gather(claim_first(), edit_and_reenter())
            assert len(reenter_done) == 1 and reenter_done[0] is not None
            async with sessions() as session:
                order1_runs = (
                    await session.execute(
                        text(
                            "SELECT id, state, trigger, error_code "
                            "FROM runs WHERE code_change_id=:pr ORDER BY created_at"
                        ),
                        {"pr": PR_NEW},
                    )
                ).all()
            assert len(order1_runs) == 2
            assert order1_runs[0][1:] == ("skipped", "webhook", "title_keyword_matched")
            assert order1_runs[1][1:] == ("queued", "rerun", None)

            # --- Order 2a: Reenter sees active queued Run -> None; claim then runs once ---
            async with sessions.begin() as session:
                await session.execute(
                    text("DELETE FROM runs WHERE code_change_id=:pr AND id != :keep"),
                    {"pr": PR_NEW, "keep": RUN_ATTEMPTED},
                )
            await _prepare_github_pr(
                sessions,
                keywords=["wip"],
                title="[WIP] Racing order 2",
                ai_review_labeled=False,
                trigger="webhook",
                run_state="queued",
                attempt=0,
            )
            async with sessions.begin() as session:
                await session.execute(
                    text("UPDATE code_changes SET title='Clean before claim' WHERE id=:pr"),
                    {"pr": PR_NEW},
                )
            async with SqlAlchemyWebhookRunUnitOfWork(sessions) as uow:
                reenter_res2a = await uow.runs.reenter_skipped_run(
                    PR_NEW,
                    HEAD,
                    datetime.now(UTC),
                    expected_installation_external_id=17,
                    triggered_by="racer2",
                )
            assert reenter_res2a is None

            pipeline_calls2a: list[UUID] = []

            async def _pipeline2a(claimed: ClaimedAttempt) -> bool:
                pipeline_calls2a.append(claimed.run_id)
                return True

            worker2a = HandleReviewRun(
                uow_factory=lambda: SqlAlchemyRunLifecycleUnitOfWork(sessions),
                pipeline=_pipeline2a,
                retry_queue=_UnusedRetryQueue(),
                check_runs=_CheckRuns(),
                worker_id="w-order2a",
                selection=SqlAlchemyBranchSelectionRule(sessions),
                now=lambda: datetime.now(UTC),
            )
            assert await worker2a.execute(RUN_ATTEMPTED) is DeliveryOutcome.ACK
            assert pipeline_calls2a == [RUN_ATTEMPTED]
            async with sessions() as session:
                order2_runs = (
                    await session.execute(
                        text(
                            "SELECT id, state, attempt, trigger FROM runs WHERE code_change_id=:pr"
                        ),
                        {"pr": PR_NEW},
                    )
                ).all()
            assert len(order2_runs) == 1
            assert order2_runs[0] == (RUN_ATTEMPTED, "running", 1, "webhook")

            # --- Order 2b: Blocked lock_for_claim EvalPlanQual fresh-snapshot proof ---
            # claim starts with [WIP] snapshot and blocks on FOR UPDATE OF runs; concurrent tx
            # commits clean title before holder commits; claim unblocks & reads fresh clean title.
            await _prepare_github_pr(
                sessions,
                keywords=["wip"],
                title="[WIP] Blocked claim",
                ai_review_labeled=False,
                trigger="webhook",
                run_state="queued",
                attempt=0,
            )
            holder_locked = asyncio.Event()

            async def hold_run_lock_while_edit_commits() -> None:
                async with sessions.begin() as hold_session:
                    await hold_session.execute(
                        text("SELECT id FROM runs WHERE id=:run FOR UPDATE"),
                        {"run": RUN_ATTEMPTED},
                    )
                    holder_locked.set()
                    await asyncio.sleep(0.15)
                    async with sessions.begin() as edit_session:
                        await edit_session.execute(
                            text(
                                "UPDATE code_changes SET title='Clean while blocked' WHERE id=:pr"
                            ),
                            {"pr": PR_NEW},
                        )

            pipeline_calls2b: list[UUID] = []

            async def _pipeline2b(claimed: ClaimedAttempt) -> bool:
                pipeline_calls2b.append(claimed.run_id)
                return True

            async def blocked_claim_sees_fresh_title() -> DeliveryOutcome:
                await holder_locked.wait()
                worker2b = HandleReviewRun(
                    uow_factory=lambda: SqlAlchemyRunLifecycleUnitOfWork(sessions),
                    pipeline=_pipeline2b,
                    retry_queue=_UnusedRetryQueue(),
                    check_runs=_CheckRuns(),
                    worker_id="w-order2b",
                    selection=SqlAlchemyBranchSelectionRule(sessions),
                    now=lambda: datetime.now(UTC),
                )
                return await worker2b.execute(RUN_ATTEMPTED)

            _, claim_res2b = await asyncio.gather(
                hold_run_lock_while_edit_commits(),
                blocked_claim_sees_fresh_title(),
            )
            assert claim_res2b is DeliveryOutcome.ACK
            assert pipeline_calls2b == [RUN_ATTEMPTED]
            async with sessions() as session:
                order2b_runs = (
                    await session.execute(
                        text(
                            "SELECT id, state, attempt, trigger FROM runs WHERE code_change_id=:pr"
                        ),
                        {"pr": PR_NEW},
                    )
                ).all()
            assert len(order2b_runs) == 1
            assert order2b_runs[0] == (RUN_ATTEMPTED, "running", 1, "webhook")
        finally:
            await engine.dispose()

    asyncio.run(scenario())
