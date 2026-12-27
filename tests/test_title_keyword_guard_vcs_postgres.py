"""GitLab and Bitbucket PostgreSQL integration tests for #447 title-keyword re-entry."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.modules.integrations.bitbucket.application.eligibility import (
    DetermineBitbucketEligibility,
)
from app.modules.integrations.bitbucket.application.request_credentials import BoundBitbucketTarget
from app.modules.integrations.gitlab.application.eligibility import DetermineGitLabEligibility
from app.modules.integrations.gitlab.application.request_credentials import BoundGitLabTarget
from app.modules.reviews.application.project_bitbucket_pull_request import (
    BitbucketPullRequestCommand,
    CanonicalBitbucketPullRequest,
    ProjectBitbucketPullRequest,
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
from app.modules.reviews.application.try_enqueue_webhook_run import (
    EnqueueStatus,
    TryEnqueueWebhookRun,
)
from app.modules.reviews.infrastructure.bitbucket_eligibility_candidates import (
    SqlAlchemyBitbucketEligibilityCandidateStore,
)
from app.modules.reviews.infrastructure.bitbucket_pull_request_projection import (
    SqlAlchemyBitbucketProjectionAuthority,
    SqlAlchemyBitbucketProjectionUnitOfWork,
    SqlAlchemyBitbucketPushCandidateReader,
)
from app.modules.reviews.infrastructure.gitlab_eligibility_candidates import (
    SqlAlchemyGitLabEligibilityCandidateStore,
)
from app.modules.reviews.infrastructure.gitlab_merge_request_projection import (
    SqlAlchemyGitLabMergeRequestProjectionLock,
    SqlAlchemyGitLabMergeRequestProjectionUnitOfWork,
)
from app.modules.reviews.infrastructure.webhook_runs import (
    SqlAlchemyWebhookRunUnitOfWork,
)
from tests.portal_postgres import (
    HEAD,
    PROMPT,
    WS_A,
    Env,
    portal_schema,
)
from tests.title_keyword_postgres_support import (
    _RecordingPublisher,
)


@pytest.fixture
def title_keyword_env() -> Iterator[Env]:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip("set TEST_DATABASE_URL to run PostgreSQL integration tests")
    with portal_schema(database_url, None) as schema:
        yield schema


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
