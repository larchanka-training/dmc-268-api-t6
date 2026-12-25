"""Unit and PostgreSQL integration tests for local quickstart demo data seeding."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.bootstrap.seed_demo import (
    DEMO_CODE_CHANGE_EXTERNAL_IDS,
    DEMO_INSTALLATION_EXTERNAL_ID,
    _demo_id,
    main,
    parse_demo_github_user_id,
    seed_demo_data,
    validate_demo_environment,
)
from app.bootstrap.seed_prompts import load_prompt_assets, seed_prompt_versions
from app.common.infrastructure.db.enums import RunState
from app.modules.analytics.infrastructure.models import UsageEvent
from app.modules.auth.application.scope import AuthScope
from app.modules.repositories.infrastructure.models import (
    ProviderInstallation,
    Repository,
    RuleVersion,
)
from app.modules.reviews.infrastructure.models import (
    CodeChange,
    CodeChangeDiff,
    Finding,
    Run,
    RunAction,
)
from app.modules.reviews.infrastructure.run_repository import SqlAlchemyRunRepository
from app.modules.workspaces.infrastructure.models import (
    GitHubUserRepositoryAccess,
    GitHubUserWorkspaceAccess,
    Workspace,
)
from tests.template_database import MigratedDatabase

pytest_plugins = ("tests.migrated_postgres",)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "env",
    [
        {"DEMO_SEED_ENABLED": "1"},
        {"DEMO_SEED_ENABLED": "true"},
        {"DEMO_SEED_ENABLED": "TRUE", "DEPLOY_ENVIRONMENT": ""},
        {"DEMO_SEED_ENABLED": "1", "DEPLOY_ENVIRONMENT": "local"},
        {"DEMO_SEED_ENABLED": "1", "DEPLOY_ENVIRONMENT": "dev"},
        {"DEMO_SEED_ENABLED": "1", "DEPLOY_ENVIRONMENT": "development"},
        {"DEMO_SEED_ENABLED": "1", "DEPLOY_ENVIRONMENT": "LOCAL"},
    ],
)
def test_validate_demo_environment_allows_explicit_opt_in_on_local_and_dev(
    env: dict[str, str],
) -> None:
    validate_demo_environment(env)


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"DEPLOY_ENVIRONMENT": ""},
        {"DEPLOY_ENVIRONMENT": "local"},
        {"DEMO_SEED_ENABLED": "0", "DEPLOY_ENVIRONMENT": "local"},
        {"DEMO_SEED_ENABLED": "false", "DEPLOY_ENVIRONMENT": "local"},
    ],
)
def test_validate_demo_environment_requires_explicit_opt_in(env: dict[str, str]) -> None:
    with pytest.raises(RuntimeError, match="DEMO_SEED_ENABLED"):
        validate_demo_environment(env)


@pytest.mark.parametrize("deploy_env", ["staging", "prod", "production", "STAGING"])
def test_validate_demo_environment_rejects_deployed_environments(deploy_env: str) -> None:
    with pytest.raises(RuntimeError, match="Refusing to seed demo data"):
        validate_demo_environment({"DEMO_SEED_ENABLED": "1", "DEPLOY_ENVIRONMENT": deploy_env})


def test_main_refuses_to_run_without_demo_seed_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", ["seed_demo"])
    monkeypatch.delenv("DEMO_SEED_ENABLED", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(RuntimeError, match="DEMO_SEED_ENABLED"):
        main()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({}, None),
        ({"DEMO_SEED_GITHUB_USER_ID": ""}, None),
        ({"DEMO_SEED_GITHUB_USER_ID": "  "}, None),
        ({"DEMO_SEED_GITHUB_USER_ID": "42"}, 42),
        ({"DEMO_SEED_GITHUB_USER_ID": " 1007 "}, 1007),
    ],
)
def test_parse_demo_github_user_id_valid(raw: dict[str, str], expected: int | None) -> None:
    assert parse_demo_github_user_id(raw) == expected


@pytest.mark.parametrize("bad_value", ["0", "-5", "abc"])
def test_parse_demo_github_user_id_rejects_invalid(bad_value: str) -> None:
    with pytest.raises(RuntimeError, match="DEMO_SEED_GITHUB_USER_ID"):
        parse_demo_github_user_id({"DEMO_SEED_GITHUB_USER_ID": bad_value})


@pytest.mark.integration
def test_seed_demo_data_populates_runs_and_is_idempotent(migrated_db: MigratedDatabase) -> None:
    database_url, schema = migrated_db.url, migrated_db.schema

    async def exercise() -> tuple[int, dict[str, int], dict[str, int]]:
        engine = create_async_engine(
            database_url,
            connect_args={"options": f"-csearch_path={schema}"},
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                await seed_prompt_versions(
                    session, load_prompt_assets(REPO_ROOT / "review" / "prompts")
                )

            async with factory.begin() as session:
                first = await seed_demo_data(session, rules_dir=REPO_ROOT / "review" / "rules")
                assert first.workspaces == 1
                assert first.installations == 1
                assert first.repositories == 2
                assert first.rule_versions == 2
                assert first.code_changes == 3
                assert first.runs == 3
                assert first.diffs == 2
                assert first.findings == 3
                assert first.actions == 4
                assert first.usage_events == 2
                assert first.workspace_grants == 0
                assert first.repository_grants == 0

            async with factory() as session:
                after_first = await _count_all(session)

            async with factory.begin() as session:
                second = await seed_demo_data(session, rules_dir=REPO_ROOT / "review" / "rules")
                assert second.total_inserted == 0

            async with factory() as session:
                after_second = await _count_all(session)
                states = set((await session.scalars(select(Run.state))).all())
                assert states == {RunState.SUCCEEDED, RunState.SKIPPED}
                inst_ext_ids = list(
                    (await session.scalars(select(ProviderInstallation.external_id))).all()
                )
                repo_ext_ids = list((await session.scalars(select(Repository.external_id))).all())
                cc_ext_ids = list((await session.scalars(select(CodeChange.external_id))).all())
                assert inst_ext_ids == [DEMO_INSTALLATION_EXTERNAL_ID]
                assert 17 not in inst_ext_ids
                assert 101 not in repo_ext_ids
                assert set(cc_ext_ids) == set(DEMO_CODE_CHANGE_EXTERNAL_IDS)

            return first.runs, after_first, after_second
        finally:
            await engine.dispose()

    runs_inserted, counts_first, counts_second = asyncio.run(exercise())
    assert runs_inserted == 3
    assert counts_first == {
        "workspaces": 1,
        "installations": 1,
        "repositories": 2,
        "rule_versions": 2,
        "code_changes": 3,
        "runs": 3,
        "diffs": 2,
        "findings": 3,
        "actions": 4,
        "usage_events": 2,
        "workspace_grants": 0,
        "repository_grants": 0,
    }
    assert counts_second == counts_first


@pytest.mark.integration
def test_seed_demo_data_grants_user_visibility_with_auth_scope(
    migrated_db: MigratedDatabase,
) -> None:
    database_url, schema = migrated_db.url, migrated_db.schema
    workspace_id: UUID = _demo_id("workspace:demo-org")

    async def exercise() -> None:
        engine = create_async_engine(
            database_url,
            connect_args={"options": f"-csearch_path={schema}"},
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                await seed_prompt_versions(
                    session, load_prompt_assets(REPO_ROOT / "review" / "prompts")
                )

            async with factory.begin() as session:
                first = await seed_demo_data(
                    session,
                    rules_dir=REPO_ROOT / "review" / "rules",
                    github_user_id=42,
                )
                assert first.workspace_grants == 1
                assert first.repository_grants == 2

            async with factory.begin() as session:
                second = await seed_demo_data(
                    session,
                    rules_dir=REPO_ROOT / "review" / "rules",
                    github_user_id=42,
                )
                assert second.total_inserted == 0

            async with factory() as session:
                granted_repo = SqlAlchemyRunRepository(
                    scope=AuthScope(user_id=42, workspace_ids=(workspace_id,)),
                    session=session,
                )
                visible_runs = await granted_repo.list_runs(
                    status=None,
                    repository=None,
                    cursor=None,
                    limit=20,
                )
                assert len(visible_runs) == 3

                ungranted_repo = SqlAlchemyRunRepository(
                    scope=AuthScope(user_id=99, workspace_ids=(workspace_id,)),
                    session=session,
                )
                hidden_runs = await ungranted_repo.list_runs(
                    status=None,
                    repository=None,
                    cursor=None,
                    limit=20,
                )
                assert hidden_runs == []
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_seed_demo_data_requires_seeded_prompts(migrated_db: MigratedDatabase) -> None:
    database_url, schema = migrated_db.url, migrated_db.schema

    async def exercise() -> None:
        engine = create_async_engine(
            database_url,
            connect_args={"options": f"-csearch_path={schema}"},
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                with pytest.raises(RuntimeError, match="seed_prompts"):
                    await seed_demo_data(session, rules_dir=REPO_ROOT / "review" / "rules")
        finally:
            await engine.dispose()

    asyncio.run(exercise())


async def _count_all(session: AsyncSession) -> dict[str, int]:
    models = {
        "workspaces": Workspace,
        "installations": ProviderInstallation,
        "repositories": Repository,
        "rule_versions": RuleVersion,
        "code_changes": CodeChange,
        "runs": Run,
        "diffs": CodeChangeDiff,
        "findings": Finding,
        "actions": RunAction,
        "usage_events": UsageEvent,
        "workspace_grants": GitHubUserWorkspaceAccess,
        "repository_grants": GitHubUserRepositoryAccess,
    }
    counts: dict[str, int] = {}
    for label, model in models.items():
        value = await session.scalar(select(func.count()).select_from(model))
        counts[label] = int(value or 0)
    return counts
