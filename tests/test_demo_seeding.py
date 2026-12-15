"""Unit and PostgreSQL integration tests for local quickstart demo data seeding."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.bootstrap.seed_demo import (
    DEMO_CODE_CHANGE_EXTERNAL_IDS,
    DEMO_INSTALLATION_EXTERNAL_ID,
    seed_demo_data,
    validate_demo_environment,
)
from app.bootstrap.seed_prompts import load_prompt_assets, seed_prompt_versions
from app.common.infrastructure.db.enums import RunState
from app.modules.analytics.infrastructure.models import UsageEvent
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
from app.modules.workspaces.infrastructure.models import Workspace
from tests.template_database import MigratedDatabase

pytest_plugins = ("tests.migrated_postgres",)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "env",
    [
        {},
        {"DEPLOY_ENVIRONMENT": ""},
        {"DEPLOY_ENVIRONMENT": "local"},
        {"DEPLOY_ENVIRONMENT": "dev"},
        {"DEPLOY_ENVIRONMENT": "development"},
        {"DEPLOY_ENVIRONMENT": "LOCAL"},
    ],
)
def test_validate_demo_environment_allows_local_and_dev(env: dict[str, str]) -> None:
    validate_demo_environment(env)


@pytest.mark.parametrize("deploy_env", ["staging", "prod", "production", "STAGING"])
def test_validate_demo_environment_rejects_deployed_environments(deploy_env: str) -> None:
    with pytest.raises(RuntimeError, match="Refusing to seed demo data"):
        validate_demo_environment({"DEPLOY_ENVIRONMENT": deploy_env})


def test_staging_bootstrap_never_runs_demo_seed() -> None:
    staging = (REPO_ROOT / "deploy" / "compose" / "staging.yml").read_text(encoding="utf-8")
    local = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert "seed_demo" not in staging
    assert local.index("alembic upgrade head") < local.index("python -m app.bootstrap.seed_prompts")
    assert local.index("python -m app.bootstrap.seed_prompts") < local.index(
        "python -m app.bootstrap.seed_demo"
    )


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
                assert first.actions == 5
                assert first.usage_events == 2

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
        "actions": 5,
        "usage_events": 2,
    }
    assert counts_second == counts_first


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


async def _count_all(session: object) -> dict[str, int]:
    from sqlalchemy.ext.asyncio import AsyncSession

    assert isinstance(session, AsyncSession)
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
    }
    counts: dict[str, int] = {}
    for label, model in models.items():
        value = await session.scalar(select(func.count()).select_from(model))
        counts[label] = int(value or 0)
    return counts
