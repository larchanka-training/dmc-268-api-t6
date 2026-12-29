"""Real PostgreSQL tests for ADR 0003 §6/§6.1 batched workspace data purge (#551)."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.common.infrastructure.db.enums import RunState
from app.modules.auth.infrastructure.models import AuthAgentDeviceFlow, AuthAgentToken
from app.modules.code_index.application.index_store import (
    IndexedFile,
    IndexedSymbol,
    IndexFence,
)
from app.modules.code_index.domain.enums import EdgeKind, IndexStatus
from app.modules.code_index.domain.keys import SymbolKey
from app.modules.code_index.infrastructure.index_store import SqlAlchemyCodeIndexUnitOfWork
from app.modules.code_index.infrastructure.models import (
    BitbucketPublishedManifest,
    BitbucketRawCheckpointBlob,
    BitbucketTreeCheckpointPage,
    CodeIndexEdge,
    CodeIndexFile,
    CodeIndexImport,
    CodeIndexState,
    CodeIndexSymbol,
)
from app.modules.repositories.infrastructure.models import (
    ProviderInstallation,
    RepoConventionDraft,
    RepoConventions,
    Repository,
    RepositoryRulesStatus,
    RuleVersion,
)
from app.modules.reviews.application.ast_resolution import ImportResolution
from app.modules.reviews.application.ast_symbols import SymbolKind
from app.modules.reviews.application.coverage_model import RunCoverage
from app.modules.reviews.application.coverage_schema import CoverageStatus
from app.modules.reviews.application.review_rules_simulation import SimulationReview
from app.modules.reviews.application.rules_simulation import (
    RulesSimulationMode,
    RulesSimulationStatus,
)
from app.modules.reviews.infrastructure.models import (
    CachedFileBlob,
    CodeChange,
    CodeChangeDiff,
    Comment,
    ContextManifest,
    ContextPayload,
    FinalReviewResult,
    Finding,
    ReviewCandidateCheckpoint,
    RulesSimulation,
    Run,
    RunAction,
    RunActionResponseBody,
    RunPolicyDocument,
    RunPolicySnapshot,
)
from app.modules.reviews.infrastructure.rules_simulation_jobs import (
    SqlAlchemySimulationJobUnitOfWork,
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
    INSTALL_B,
    PR_B,
    PR_OPEN,
    REPO_A,
    REPO_B,
    RULE_A,
    RULE_B,
    RUN_ATTEMPTED,
    RUN_B,
    RUN_DONE,
    WS_A,
    WS_B,
    Env,
)
from tests.rules_simulation_fakes import STORED_CONTEXT, STORED_FINDING
from tests.rules_simulation_postgres import SIMULATION, run_scenario, store_simulation

_USER_ID = 42

pytestmark = pytest.mark.integration
pytest_plugins = ("tests.portal_postgres",)

_NOW = datetime(2026, 12, 26, 16, 0, tzinfo=UTC)
_EMPTY_RULES_SHA256 = RuleVersion.from_rules(
    repository_id=UUID(int=0), version=1, rules=[]
).checksum


async def _repo_full_name(factory: async_sessionmaker[AsyncSession], repo_id: UUID) -> str:
    async with factory() as session:
        name = await session.scalar(select(Repository.full_name).where(Repository.id == repo_id))
        assert name is not None
        return name


async def _seed_rag_for_repo(session: AsyncSession, repo_id: UUID) -> None:
    session.add(CodeIndexState(repository_id=repo_id, generation=1, status=IndexStatus.READY))
    await session.flush()
    session.add(
        BitbucketTreeCheckpointPage(
            repository_id=repo_id,
            directory_key="1" * 64,
            cursor_key="2" * 64,
            target_sha="a" * 40,
            binding_generation=1,
            index_generation=1,
            directory="src",
            cursor={},
            payload={"entries": []},
            bytes_read=10,
            attempts=1,
            complete=True,
        )
    )
    session.add(
        BitbucketRawCheckpointBlob(
            repository_id=repo_id,
            path_key="3" * 64,
            target_sha="a" * 40,
            binding_generation=1,
            index_generation=1,
            path="src/secret.py",
            body=b"secret",
        )
    )
    session.add(
        BitbucketPublishedManifest(
            repository_id=repo_id,
            commit_sha="a" * 40,
            binding_generation=1,
            index_generation=1,
            entries=[{"path": "src/secret.py"}],
        )
    )
    session.add(
        CodeIndexFile(
            repository_id=repo_id,
            generation=1,
            valid_from=1,
            valid_to=None,
            path="src/secret.py",
            blob_sha="b" * 40,
        )
    )
    session.add(
        CodeIndexSymbol(
            repository_id=repo_id,
            generation=1,
            valid_from=1,
            valid_to=None,
            path="src/secret.py",
            qualified_name="secret_fn",
            kind=SymbolKind.FUNCTION,
            disambiguator=0,
            start_line=1,
            end_line=5,
        )
    )
    session.add(
        CodeIndexEdge(
            repository_id=repo_id,
            generation=1,
            valid_from=1,
            valid_to=None,
            path="src/secret.py",
            kind=EdgeKind.IMPORTS,
            target_path="src/lib.py",
            target_name="",
        )
    )
    session.add(
        CodeIndexImport(
            repository_id=repo_id,
            generation=1,
            valid_from=1,
            valid_to=None,
            path="src/secret.py",
            specifier="./lib",
            resolution=ImportResolution.RESOLVED,
            target_path="src/lib.py",
        )
    )


async def _seed_repo_state(
    session: AsyncSession, repo_id: UUID, repo_name: str, ws_id: UUID, inst_id: UUID, rule_id: UUID
) -> None:
    prompt_id = await session.scalar(select(Run.prompt_version_id).where(Run.id == RUN_DONE))
    assert prompt_id is not None
    conventions = RepoConventions(
        id=uuid4(),
        repository_id=repo_id,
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
            repository_id=repo_id,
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
            repository_id=repo_id,
            blob_sha="f" * 40,
            content="secret code",
            expires_at=_NOW + timedelta(days=1),
        )
    )
    session.add(
        RulesSimulation(
            id=uuid4(),
            repository_id=repo_id,
            github_user_id=_USER_ID,
            mode=RulesSimulationMode.CODE,
            path="secret/module.py",
            content="SECRET_CODE = 1",
            rules_md="# Secret rule",
            status=RulesSimulationStatus.SUCCEEDED,
            findings=[{"path": "secret/module.py", "line": 1, "body": "SECRET_QUOTE"}],
            error_code=None,
            created_at=_NOW,
            finished_at=_NOW,
        )
    )
    if ws_id == WS_A:
        session.add(
            RulesSimulation(
                id=uuid4(),
                repository_id=repo_id,
                github_user_id=_USER_ID,
                mode=RulesSimulationMode.CODE,
                path="secret/failed.py",
                content="SECRET_FAILED = 1",
                rules_md="# Secret failed rule",
                status=RulesSimulationStatus.FAILED,
                findings=None,
                error_code="internal_error",
                created_at=_NOW,
                finished_at=_NOW,
            )
        )
    session.add(
        AuthAgentToken(
            id=uuid4(),
            token_hash=("7" if ws_id == WS_A else "8") * 64,
            github_user_id=_USER_ID if ws_id == WS_A else _USER_ID + 1,
            repository_id=repo_id,
            workspace_id=ws_id,
            expires_at=_NOW + timedelta(days=7),
        )
    )
    session.add(
        AuthAgentDeviceFlow(
            code_hash=("1" if ws_id == WS_A else "9") * 64,
            repository=repo_name.upper(),
            expires_at=_NOW + timedelta(minutes=10),
            interval=5,
            next_poll_at=_NOW,
        )
    )
    session.add(GitHubUserWorkspaceAccess(github_user_id=777, workspace_id=ws_id))
    session.add(
        GitHubUserRepositoryAccess(
            github_user_id=777,
            provider_installation_id=inst_id,
            repository_external_id=101 if ws_id == WS_A else 202,
        )
    )
    session.add(
        GitHubInstallationAccessRevocation(
            provider_installation_id=inst_id, repository_external_id=0, revoked_at=_NOW
        )
    )
    await _seed_rag_for_repo(session, repo_id)


async def _seed_run_artifacts(
    session: AsyncSession, run_id: UUID, repo_id: UUID, pr_id: UUID, rule_id: UUID
) -> None:
    await session.execute(update(Run).where(Run.id == run_id).values(base_ref="main"))
    snapshot_id = uuid4()
    session.add(
        RunPolicySnapshot(
            run_id=run_id,
            snapshot_id=snapshot_id,
            repository_id=repo_id,
            schema_version=1,
            policy_base_sha="a" * 40,
            ignore_patterns=["dist/**"],
            ignore_digest="b" * 64,
            parser_profile="default",
            parser_version="1",
            matcher_version="1",
            limits_version="1",
            builtin_exclusions_version="1",
            priority_matcher_version="1",
            service_defaults_rule_version_id=rule_id,
            defaults_checksum="c" * 64,
            prompt_bindings={},
            execution_profile={},
            policy_digest="d" * 64,
        )
    )
    await session.flush()
    session.add(
        RunPolicyDocument(
            id=uuid4(),
            run_id=run_id,
            path=".review/rules.md",
            presence="present",
            blob_oid="a" * 40,
            raw_sha256="b" * 64,
            text_sha256="c" * 64,
            raw_bytes=b"secret rules",
            text="secret rules",
            byte_count=12,
            line_count=1,
        )
    )
    session.add(
        ContextManifest(
            id=uuid4(),
            run_id=run_id,
            attempt=1,
            call_id=uuid4(),
            stage="review",
            recovery_kind="none",
            policy_snapshot_id=snapshot_id,
            digest="e" * 64,
            rendered_messages_sha256="f" * 64,
            prompt_checksum="0" * 64,
            model_profile_version="1" * 64,
            block_count=1,
            input_tokens=10,
            blocks=[{"text": "secret"}],
        )
    )
    action_body = RunActionResponseBody(id=uuid4(), run_id=run_id, body={"raw": "secret"})
    session.add(action_body)
    session.add(
        RunAction(
            id=uuid4(),
            run_id=run_id,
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
            run_id=run_id,
            code_change_id=pr_id,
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
            run_id=run_id,
            schema_version=1,
            summary={"status": "ready"},
            s3_ref=None,
        )
    )
    session.add(
        ReviewCandidateCheckpoint(
            id=uuid4(),
            run_id=run_id,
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
            run_id=run_id,
            source_attempt=1,
            result={"secret": True},
            publication_plan={"secret": True},
            digest="3" * 64,
        )
    )


async def _seed_both_workspaces(factory: async_sessionmaker[AsyncSession]) -> datetime:
    repo_a_name = await _repo_full_name(factory, REPO_A)
    repo_b_name = await _repo_full_name(factory, REPO_B)
    async with factory.begin() as session:
        await session.execute(
            update(Workspace)
            .where(Workspace.id == WS_A)
            .values(status=WorkspaceStatus.DELETED, deleted_at=_NOW - timedelta(minutes=5))
        )
        updated_before = await session.scalar(select(Run.updated_at).where(Run.id == RUN_DONE))
        assert updated_before is not None
        await session.execute(
            update(RuleVersion)
            .where(RuleVersion.id == RULE_B)
            .values(rules=[{"id": "keep-b", "text": "keep"}])
        )
        await _seed_repo_state(session, REPO_A, repo_a_name, WS_A, INSTALL_A, RULE_A)
        await _seed_repo_state(session, REPO_B, repo_b_name, WS_B, INSTALL_B, RULE_B)
        await _seed_run_artifacts(session, RUN_DONE, REPO_A, PR_OPEN, RULE_A)
        await _seed_run_artifacts(session, RUN_B, REPO_B, PR_B, RULE_B)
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
    return updated_before


def _repo_deleted_checks(repo_id: UUID) -> tuple[tuple[type[Any], Any, UUID], ...]:
    return (
        (RepositoryRulesStatus, RepositoryRulesStatus.repository_id, repo_id),
        (CachedFileBlob, CachedFileBlob.repository_id, repo_id),
        (CodeIndexState, CodeIndexState.repository_id, repo_id),
        (CodeIndexFile, CodeIndexFile.repository_id, repo_id),
        (CodeIndexSymbol, CodeIndexSymbol.repository_id, repo_id),
        (CodeIndexEdge, CodeIndexEdge.repository_id, repo_id),
        (CodeIndexImport, CodeIndexImport.repository_id, repo_id),
        (BitbucketTreeCheckpointPage, BitbucketTreeCheckpointPage.repository_id, repo_id),
        (BitbucketRawCheckpointBlob, BitbucketRawCheckpointBlob.repository_id, repo_id),
        (BitbucketPublishedManifest, BitbucketPublishedManifest.repository_id, repo_id),
    )


def _run_deleted_checks(run_id: UUID) -> tuple[tuple[type[Any], Any, UUID], ...]:
    return (
        (CodeChangeDiff, CodeChangeDiff.run_id, run_id),
        (ContextPayload, ContextPayload.run_id, run_id),
        (ContextManifest, ContextManifest.run_id, run_id),
        (RunPolicyDocument, RunPolicyDocument.run_id, run_id),
        (RunPolicySnapshot, RunPolicySnapshot.run_id, run_id),
        (RunActionResponseBody, RunActionResponseBody.run_id, run_id),
        (ReviewCandidateCheckpoint, ReviewCandidateCheckpoint.run_id, run_id),
    )


async def _assert_matrix_counts(session: AsyncSession) -> None:
    empty_checks: tuple[tuple[Any, Any, UUID], ...] = (
        *_repo_deleted_checks(REPO_A),
        *_run_deleted_checks(RUN_DONE),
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
    )
    for model, col, val in empty_checks:
        count = await session.scalar(select(func.count()).select_from(model).where(col == val))
        assert count == 0, model

    present_checks: tuple[tuple[Any, Any, UUID], ...] = (
        *_repo_deleted_checks(REPO_B),
        *_run_deleted_checks(RUN_B),
        (GitHubUserWorkspaceAccess, GitHubUserWorkspaceAccess.workspace_id, WS_B),
        (
            GitHubUserRepositoryAccess,
            GitHubUserRepositoryAccess.provider_installation_id,
            INSTALL_B,
        ),
        (
            GitHubInstallationAccessRevocation,
            GitHubInstallationAccessRevocation.provider_installation_id,
            INSTALL_B,
        ),
    )
    for model, col, val in present_checks:
        count = await session.scalar(select(func.count()).select_from(model).where(col == val))
        assert (count or 0) >= 1, model


async def _assert_full_outcome(
    factory: async_sessionmaker[AsyncSession], updated_before: datetime
) -> None:
    async with factory() as session:
        await _assert_matrix_counts(session)
        assert await session.scalar(select(func.count()).select_from(AuthAgentDeviceFlow)) == 1
        assert await session.scalar(select(func.count()).select_from(Comment)) == 1

        ws_a = await session.get(Workspace, WS_A)
        assert ws_a is not None and ws_a.name == f"Deleted Workspace {WS_A}"
        assert ws_a.data_purged_at == _NOW

        repo_a = await session.get(Repository, REPO_A)
        assert repo_a is not None and repo_a.full_name == f"deleted-repo-{REPO_A}"
        assert repo_a.default_branch == "deleted"
        assert repo_a.web_url == f"https://deleted.local/{REPO_A}"

        inst_a = await session.get(ProviderInstallation, INSTALL_A)
        assert inst_a is not None and inst_a.account_external_id is None
        assert inst_a.provider_metadata == {} and inst_a.deleted_at is not None

        rule_a = await session.get(RuleVersion, RULE_A)
        assert rule_a is not None and rule_a.rules == [] and rule_a.checksum == _EMPTY_RULES_SHA256
        rule_b = await session.get(RuleVersion, RULE_B)
        assert rule_b is not None and rule_b.rules != []

        run_a = await session.get(Run, RUN_DONE)
        assert run_a is not None and run_a.base_ref is None and run_a.review_body is None
        assert run_a.error_message is None and run_a.triggered_by == "deleted-user"
        assert run_a.data_purged_at == _NOW and run_a.updated_at == updated_before
        run_b = await session.get(Run, RUN_B)
        assert run_b is not None and run_b.data_purged_at is None and run_b.base_ref == "main"

        sims_a = list(
            await session.scalars(
                select(RulesSimulation)
                .where(RulesSimulation.repository_id == REPO_A)
                .order_by(RulesSimulation.status)
            )
        )
        assert len(sims_a) == 2
        by_status = {sim.status: sim for sim in sims_a}
        sim_a_ok = by_status[RulesSimulationStatus.SUCCEEDED]
        assert (sim_a_ok.path, sim_a_ok.content, sim_a_ok.rules_md, sim_a_ok.findings) == (
            "[DELETED]",
            "",
            "",
            [],
        )
        sim_a_err = by_status[RulesSimulationStatus.FAILED]
        assert (sim_a_err.path, sim_a_err.content, sim_a_err.rules_md, sim_a_err.findings) == (
            "[DELETED]",
            "",
            "",
            None,
        )
        sim_b = await session.scalar(
            select(RulesSimulation).where(RulesSimulation.repository_id == REPO_B)
        )
        assert sim_b is not None and sim_b.content == "SECRET_CODE = 1"
        assert sim_b.findings == [{"path": "secret/module.py", "line": 1, "body": "SECRET_QUOTE"}]

        tok_a = await session.scalar(
            select(AuthAgentToken).where(AuthAgentToken.workspace_id == WS_A)
        )
        assert tok_a is not None and tok_a.revoked_at == _NOW
        tok_b = await session.scalar(
            select(AuthAgentToken).where(AuthAgentToken.workspace_id == WS_B)
        )
        assert tok_b is not None and tok_b.revoked_at is None

        pr_a = await session.get(CodeChange, PR_OPEN)
        assert pr_a is not None and (pr_a.title, pr_a.author_login) == ("[DELETED]", "deleted-user")
        conv = await session.scalar(
            select(RepoConventions).where(RepoConventions.repository_id == REPO_A)
        )
        assert conv is not None and conv.agents_md == "" and conv.languages == {}
        draft = await session.scalar(
            select(RepoConventionDraft).where(RepoConventionDraft.repo_conventions_id == conv.id)
        )
        assert draft is not None and draft.files == []
        action = await session.scalar(select(RunAction).where(RunAction.run_id == RUN_DONE))
        assert action is not None and (action.request, action.response, action.response_ref) == (
            {},
            None,
            None,
        )
        finding = await session.scalar(select(Finding).where(Finding.run_id == RUN_DONE))
        assert finding is not None and (finding.title, finding.body, finding.file_path) == (
            "[DELETED]",
            "",
            "[DELETED]",
        )
        final = await session.get(FinalReviewResult, RUN_DONE)
        assert final is not None and (final.result, final.publication_plan) == ({}, {})


def test_purge_workspace_full_matrix_batched_and_isolated(portal_env: Env) -> None:
    async def run() -> None:
        engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            await _seed_both_workspaces(factory)
            async with factory() as session:
                updated_before = await session.scalar(
                    select(Run.updated_at).where(Run.id == RUN_DONE)
                )
            assert updated_before is not None
            use_case = PurgeWorkspaceData(
                lambda: SqlAlchemyPurgeWorkspaceDataUnitOfWork(factory),
                clock=lambda: _NOW,
                batch_size=2,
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
            assert result.runs_count == 3
            assert result.repositories_count == 1
            assert result.agent_flows_deleted == 1
            assert result.rag_rows_deleted == 5
            assert result.access_rows_deleted == 5
            assert result.artifacts_deleted == 9

            await _assert_full_outcome(factory, updated_before)

            second = await use_case.execute(WS_A)
            assert second is not None and second.already_purged is True
            assert second.purged_at == _NOW
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_purge_waits_for_inflight_code_index_write_and_leaves_no_rows(portal_env: Env) -> None:
    async def run() -> None:
        engine = portal_env.engine()
        purge_engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        purge_factory = async_sessionmaker(purge_engine, expire_on_commit=False)
        lease_token = uuid4()
        try:
            async with factory.begin() as session:
                await session.execute(
                    update(Workspace)
                    .where(Workspace.id == WS_A)
                    .values(status=WorkspaceStatus.DELETED, deleted_at=_NOW - timedelta(minutes=5))
                )
                await session.execute(
                    update(Run)
                    .where(Run.id == RUN_ATTEMPTED)
                    .values(state=RunState.CANCELLED, finished_at=_NOW)
                )
                session.add(
                    CodeIndexState(
                        repository_id=REPO_A,
                        generation=1,
                        reserved_publication=1,
                        status=IndexStatus.BUILDING,
                        lease_token=lease_token,
                        lease_expires_at=datetime.now(UTC) + timedelta(minutes=10),
                    )
                )

            fence = IndexFence(generation=1, publication=1, token=lease_token)
            file = IndexedFile(
                path="src/inflight.py",
                blob_sha="1" * 40,
                symbols=(
                    IndexedSymbol(
                        key=SymbolKey(
                            path="src/inflight.py",
                            qualified_name="inflight_fn",
                            kind=SymbolKind.FUNCTION,
                            disambiguator=0,
                        ),
                        start_line=1,
                        end_line=3,
                    ),
                ),
                edges=(),
                imports=(),
            )
            use_case = PurgeWorkspaceData(
                lambda: SqlAlchemyPurgeWorkspaceDataUnitOfWork(purge_factory),
                clock=lambda: _NOW,
            )
            async with SqlAlchemyCodeIndexUnitOfWork(factory) as batch:
                batch_pid = await batch.session.scalar(text("SELECT pg_backend_pid()"))
                await batch.index.replace_file(REPO_A, fence, file)
                purging = asyncio.create_task(use_case.execute(WS_A))
                for _ in range(100):
                    await batch.session.execute(text("SELECT pg_stat_clear_snapshot()"))
                    waiting = await batch.session.scalar(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE wait_event_type = 'Lock' "
                            "AND :pid = ANY(pg_blocking_pids(pid))"
                        ),
                        {"pid": batch_pid},
                    )
                    if waiting:
                        break
                    await asyncio.sleep(0.02)
                assert waiting, "purge did not wait on active CodeIndexState lock"
                await batch.commit()

            await asyncio.wait_for(purging, 5)
            async with factory() as session:
                for model in (
                    CodeIndexState,
                    CodeIndexFile,
                    CodeIndexSymbol,
                    CodeIndexEdge,
                    CodeIndexImport,
                ):
                    count = await session.scalar(
                        select(func.count()).select_from(model).where(model.repository_id == REPO_A)
                    )
                    assert count == 0, model.__tablename__
        finally:
            await purge_engine.dispose()
            await engine.dispose()

    asyncio.run(run())


def test_purge_stops_inflight_rules_simulation_before_late_succeed(portal_env: Env) -> None:
    async def run() -> None:
        engine = portal_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        sim_id = uuid4()
        try:
            async with factory.begin() as session:
                await session.execute(
                    update(Workspace)
                    .where(Workspace.id == WS_A)
                    .values(status=WorkspaceStatus.DELETED, deleted_at=_NOW - timedelta(minutes=5))
                )
                await session.execute(
                    update(Run)
                    .where(Run.id == RUN_ATTEMPTED)
                    .values(state=RunState.CANCELLED, finished_at=_NOW)
                )
                session.add(
                    RulesSimulation(
                        id=sim_id,
                        repository_id=REPO_A,
                        github_user_id=_USER_ID,
                        mode=RulesSimulationMode.CODE,
                        path="secret/inflight.py",
                        content="SECRET_INFLIGHT = 1",
                        rules_md="# Secret inflight rule",
                        status=RulesSimulationStatus.QUEUED,
                        created_at=_NOW,
                    )
                )

            async with SqlAlchemySimulationJobUnitOfWork(factory) as jobs:
                claimed = await jobs.simulations.claim(sim_id)
                assert claimed is not None
                await jobs.commit()

            use_case = PurgeWorkspaceData(
                lambda: SqlAlchemyPurgeWorkspaceDataUnitOfWork(factory),
                clock=lambda: _NOW,
            )
            result = await use_case.execute(WS_A)
            assert result is not None and not result.already_purged

            async with SqlAlchemySimulationJobUnitOfWork(factory) as jobs:
                written = await jobs.simulations.succeed(
                    sim_id,
                    SimulationReview(
                        (dataclasses.replace(STORED_FINDING, body="SECRET_INFLIGHT"),),
                        RunCoverage(CoverageStatus.COMPLETE, 1),
                        context=STORED_CONTEXT,
                    ),
                    now=_NOW,
                )
                await jobs.commit()
            assert written is False

            async with factory() as session:
                sim = await session.get(RulesSimulation, sim_id)
                assert sim is not None
                assert sim.status is RulesSimulationStatus.FAILED
                assert sim.error_code == "workspace_deleted"
                assert sim.finished_at == _NOW
                assert (sim.path, sim.content, sim.rules_md, sim.findings) == (
                    "[DELETED]",
                    "",
                    "",
                    None,
                )
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_purge_erases_the_names_of_client_code_in_a_finished_simulation(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await store_simulation(factory, SIMULATION)
        async with SqlAlchemySimulationJobUnitOfWork(factory) as jobs:
            review = SimulationReview(
                (STORED_FINDING,), RunCoverage(CoverageStatus.COMPLETE, 1), context=STORED_CONTEXT
            )
            assert await jobs.simulations.succeed(SIMULATION, review, now=_NOW)
            await jobs.commit()
        async with factory.begin() as session:
            await session.execute(
                update(Workspace)
                .where(Workspace.id == WS_A)
                .values(status=WorkspaceStatus.DELETED, deleted_at=_NOW - timedelta(minutes=5))
            )
            await session.execute(
                update(Run)
                .where(Run.id == RUN_ATTEMPTED)
                .values(state=RunState.CANCELLED, finished_at=_NOW)
            )

        use_case = PurgeWorkspaceData(
            lambda: SqlAlchemyPurgeWorkspaceDataUnitOfWork(factory), clock=lambda: _NOW
        )
        assert await use_case.execute(WS_A) is not None

        async with factory() as session:
            stored = await session.get(RulesSimulation, SIMULATION)
        assert stored is not None
        assert (stored.status, stored.findings) == (RulesSimulationStatus.SUCCEEDED, [])
        assert stored.context is None

    run_scenario(portal_env, scenario)
