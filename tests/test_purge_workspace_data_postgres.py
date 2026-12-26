"""Real PostgreSQL tests for ADR 0003 §6/§6.1 deleted-workspace data purge (#551)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from uuid import uuid4

import pytest
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.infrastructure.db.enums import RunState
from app.modules.auth.infrastructure.models import AuthAgentDeviceFlow
from app.modules.code_index.infrastructure.models import CodeIndexState
from app.modules.repositories.infrastructure.models import (
    ProviderInstallation,
    RepoConventionDraft,
    RepoConventions,
    Repository,
    RepositoryRulesStatus,
    RuleVersion,
)
from app.modules.reviews.infrastructure.models import (
    CachedFileBlob,
    CodeChange,
    CodeChangeDiff,
    Comment,
    ContextPayload,
    FinalReviewResult,
    Finding,
    ReviewCandidateCheckpoint,
    Run,
    RunAction,
    RunActionResponseBody,
)
from app.modules.workspaces.application.purge_workspace_data import (
    PurgeWorkspaceData,
    WorkspaceHasActiveRunsError,
)
from app.modules.workspaces.domain.status import WorkspaceStatus
from app.modules.workspaces.infrastructure.models import (
    GitHubInstallationAccessRevocation,
    GitHubUserRepositoryAccess,
    GitHubUserWorkspaceAccess,
    Workspace,
)
from app.modules.workspaces.infrastructure.purge_workspace_data_store import (
    SqlAlchemyPurgeWorkspaceDataUnitOfWork,
)
from tests.portal_postgres import (
    INSTALL_A,
    PR_OPEN,
    REPO_A,
    REPO_B,
    RULE_A,
    RUN_ATTEMPTED,
    RUN_B,
    RUN_DONE,
    WS_A,
    WS_B,
    Env,
)

pytestmark = pytest.mark.integration
pytest_plugins = ("tests.portal_postgres",)

_NOW = datetime(2026, 12, 26, 16, 0, tzinfo=UTC)
_EMPTY_RULES_SHA256 = sha256(b"[]").hexdigest()


async def _seed_workspace_artifacts(
    factory: async_sessionmaker[AsyncSession],
) -> tuple[str, datetime]:
    repo_name = await _repo_full_name(factory)
    async with factory.begin() as session:
        await session.execute(
            update(Workspace)
            .where(Workspace.id == WS_A)
            .values(status=WorkspaceStatus.DELETED, deleted_at=_NOW - timedelta(minutes=5))
        )
        updated_before = await session.scalar(select(Run.updated_at).where(Run.id == RUN_DONE))
        assert updated_before is not None
        await _seed_repo_and_rag_rows(session, repo_name)
        await _seed_run_and_finding_rows(session)
        await _seed_access_rows(session)
    return repo_name, updated_before


async def _repo_full_name(factory: async_sessionmaker[AsyncSession]) -> str:
    async with factory() as session:
        name = await session.scalar(select(Repository.full_name).where(Repository.id == REPO_A))
        assert name is not None
        return name


async def _seed_repo_and_rag_rows(session: AsyncSession, repo_name: str) -> None:
    prompt_id = await session.scalar(select(Run.prompt_version_id).where(Run.id == RUN_DONE))
    assert prompt_id is not None
    conventions = RepoConventions(
        id=uuid4(),
        repository_id=REPO_A,
        agents_md_sha="a" * 40,
        prompt_version_id=prompt_id,
        policy_key="b" * 64,
        agents_md="secret internal rules",
        key_patterns=["pattern"],
        recommendations=["rec"],
        languages={"python": 10},
    )
    session.add(conventions)
    await session.flush()
    session.add(
        RepoConventionDraft(
            id=uuid4(), repo_conventions_id=conventions.id, files=[{"path": "secret.py"}]
        )
    )
    session.add(
        RepositoryRulesStatus(
            repository_id=REPO_A,
            status="present",
            branch="main",
            sha="c" * 40,
            content="secret rules.md",
            checksum="d" * 64,
            ignore_masks=["dist/**"],
            diagnostics=[],
            checked_at=_NOW,
        )
    )
    session.add(
        CachedFileBlob(
            id=uuid4(),
            repository_id=REPO_A,
            blob_sha="f" * 40,
            content="secret code",
            expires_at=_NOW + timedelta(days=1),
        )
    )
    session.add(CodeIndexState(repository_id=REPO_A, generation=1))
    session.add(
        AuthAgentDeviceFlow(
            code_hash="1" * 64,
            repository=repo_name.upper(),
            expires_at=_NOW + timedelta(minutes=10),
            interval=5,
            next_poll_at=_NOW,
        )
    )


async def _seed_run_and_finding_rows(session: AsyncSession) -> None:
    action_body = RunActionResponseBody(id=uuid4(), run_id=RUN_DONE, body={"raw": "secret"})
    session.add(action_body)
    session.add(
        RunAction(
            id=uuid4(),
            run_id=RUN_DONE,
            index=10,
            tool="tool.secret",
            request={"prompt": "secret"},
            response=None,
            response_ref=str(action_body.id),
            started_at=_NOW,
            duration_ms=12,
        )
    )
    session.add(
        CodeChangeDiff(
            id=uuid4(),
            run_id=RUN_DONE,
            code_change_id=PR_OPEN,
            head_sha="a" * 40,
            filename="secret.py",
            status="modified",
            additions=1,
            deletions=0,
            changes=1,
            patch="@@ -1 +1 @@\n+secret",
            review_patch="@@ -1 +1 @@\n+secret",
        )
    )
    session.add(
        ContextPayload(
            id=uuid4(),
            run_id=RUN_DONE,
            schema_version=1,
            summary={"status": "ready"},
            s3_ref=None,
        )
    )
    session.add(
        ReviewCandidateCheckpoint(
            id=uuid4(),
            run_id=RUN_DONE,
            attempt=1,
            accepted_output={"secret": True},
            fitted_context={"secret": True},
            candidates=[],
            dropped=[],
            incomplete_paths=[],
            payload_sha256="2" * 64,
        )
    )
    session.add(
        FinalReviewResult(
            run_id=RUN_DONE,
            source_attempt=1,
            result={"secret": True},
            publication_plan={"secret": True},
            digest="3" * 64,
        )
    )
    finding_id = await session.scalar(select(Finding.id).where(Finding.run_id == RUN_DONE))
    assert finding_id is not None
    session.add(
        Comment(
            id=uuid4(),
            finding_id=finding_id,
            github_review_id=101,
            github_comment_id=202,
            findings_hash="4" * 64,
        )
    )


async def _seed_access_rows(session: AsyncSession) -> None:
    session.add(GitHubUserWorkspaceAccess(github_user_id=777, workspace_id=WS_A))
    session.add(
        GitHubUserRepositoryAccess(
            github_user_id=777, provider_installation_id=INSTALL_A, repository_external_id=101
        )
    )
    session.add(
        GitHubInstallationAccessRevocation(
            provider_installation_id=INSTALL_A,
            repository_external_id=0,
            revoked_at=_NOW,
        )
    )


async def _assert_purged_and_isolated(
    factory: async_sessionmaker[AsyncSession], updated_before: datetime
) -> None:
    async with factory() as session:
        ws_a = await session.get(Workspace, WS_A)
        assert ws_a is not None
        assert ws_a.name == f"Deleted Workspace {WS_A}"
        assert ws_a.data_purged_at == _NOW

        repo_a = await session.get(Repository, REPO_A)
        assert repo_a is not None
        assert repo_a.full_name == f"deleted-repo-{REPO_A}"
        assert repo_a.web_url == f"https://deleted.local/{REPO_A}"

        inst_a = await session.get(ProviderInstallation, INSTALL_A)
        assert inst_a is not None
        assert inst_a.account_external_id is None
        assert inst_a.provider_metadata == {}
        assert inst_a.deleted_at is not None

        rule_a = await session.get(RuleVersion, RULE_A)
        assert rule_a is not None
        assert rule_a.rules == []
        assert rule_a.checksum == _EMPTY_RULES_SHA256

        run_a = await session.get(Run, RUN_DONE)
        assert run_a is not None
        assert run_a.review_body is None
        assert run_a.error_message is None
        assert run_a.triggered_by == "deleted-user"
        assert run_a.data_purged_at == _NOW
        assert run_a.updated_at == updated_before

        for model, col, val in (
            (RepositoryRulesStatus, RepositoryRulesStatus.repository_id, REPO_A),
            (CachedFileBlob, CachedFileBlob.repository_id, REPO_A),
            (CodeIndexState, CodeIndexState.repository_id, REPO_A),
            (CodeChangeDiff, CodeChangeDiff.run_id, RUN_DONE),
            (ContextPayload, ContextPayload.run_id, RUN_DONE),
            (RunActionResponseBody, RunActionResponseBody.run_id, RUN_DONE),
            (ReviewCandidateCheckpoint, ReviewCandidateCheckpoint.run_id, RUN_DONE),
            (GitHubUserWorkspaceAccess, GitHubUserWorkspaceAccess.workspace_id, WS_A),
            (
                GitHubUserRepositoryAccess,
                GitHubUserRepositoryAccess.provider_installation_id,
                INSTALL_A,
            ),
            (
                GitHubInstallationAccessRevocation,
                GitHubInstallationAccessRevocation.provider_installation_id,
                INSTALL_A,
            ),
        ):
            count = await session.scalar(select(func.count()).select_from(model).where(col == val))
            assert count == 0, model.__tablename__

        assert await session.scalar(select(func.count()).select_from(AuthAgentDeviceFlow)) == 0
        assert await session.scalar(select(func.count()).select_from(Comment)) == 1
        assert (await session.get(Workspace, WS_B)) is not None
        repo_b = await session.get(Repository, REPO_B)
        assert repo_b is not None and "deleted-repo-" not in repo_b.full_name
        run_b = await session.get(Run, RUN_B)
        assert run_b is not None and run_b.data_purged_at is None


async def _assert_anonymized_rows(factory: async_sessionmaker[AsyncSession]) -> None:
    async with factory() as session:
        pr = await session.get(CodeChange, PR_OPEN)
        assert pr is not None
        assert (pr.title, pr.description, pr.author_login) == ("[DELETED]", None, "deleted-user")
        assert (pr.source_branch, pr.target_branch) == ("deleted", "deleted")
        assert pr.web_url == "https://redacted.local"

        conv = await session.scalar(
            select(RepoConventions).where(RepoConventions.repository_id == REPO_A)
        )
        assert conv is not None
        assert (conv.key_patterns, conv.recommendations, conv.languages, conv.agents_md) == (
            [],
            [],
            {},
            "",
        )
        draft = await session.scalar(
            select(RepoConventionDraft).where(RepoConventionDraft.repo_conventions_id == conv.id)
        )
        assert draft is not None and draft.files == []

        action = await session.scalar(select(RunAction).where(RunAction.run_id == RUN_DONE))
        assert action is not None
        assert (action.request, action.response, action.response_ref) == ({}, None, None)

        finding = await session.scalar(select(Finding).where(Finding.run_id == RUN_DONE))
        assert finding is not None
        assert (finding.title, finding.body, finding.suggestion, finding.file_path) == (
            "[DELETED]",
            "",
            None,
            "[DELETED]",
        )
        assert (finding.rule_name, finding.rule_link) == (None, None)

        final = await session.get(FinalReviewResult, RUN_DONE)
        assert final is not None and (final.result, final.publication_plan) == ({}, {})


def test_purge_workspace_refuses_active_runs_then_cleans_and_is_idempotent(
    portal_env: Env,
) -> None:
    async def run() -> None:
        engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            _, updated_before = await _seed_workspace_artifacts(factory)
            use_case = PurgeWorkspaceData(
                lambda: SqlAlchemyPurgeWorkspaceDataUnitOfWork(factory),
                clock=lambda: _NOW,
            )
            with pytest.raises(WorkspaceHasActiveRunsError) as exc_info:
                await use_case.execute(WS_A)
            assert exc_info.value.active_run_count == 1

            async with factory.begin() as session:
                await session.execute(
                    update(Run)
                    .where(Run.id == RUN_ATTEMPTED)
                    .values(state=RunState.CANCELLED, finished_at=_NOW)
                )

            result = await use_case.execute(WS_A)
            assert result is not None and not result.already_purged
            assert result.repositories_count == 1
            assert result.runs_count == 3
            assert result.agent_flows_deleted == 1
            assert result.rag_rows_deleted == 1
            # 3 seeded here + 2 pre-seeded by portal_postgres for WS_A/INSTALL_A.
            assert result.access_rows_deleted == 5
            assert result.artifacts_deleted == 6

            await _assert_purged_and_isolated(factory, updated_before)
            await _assert_anonymized_rows(factory)

            second = await use_case.execute(WS_A)
            assert second is not None and second.already_purged is True
            assert second.purged_at == _NOW
        finally:
            await engine.dispose()

    asyncio.run(run())
