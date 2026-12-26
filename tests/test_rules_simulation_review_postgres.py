"""The review of pasted code on PostgreSQL (#311 Part 3): its pins, its spend and no Run.

Opt-in: ``TEST_DATABASE_URL``. The packaged prompts and default rules are seeded as on a stand;
the model provider is an ``httpx.MockTransport``.
"""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bootstrap.llm_gateway import build_simulation_gateway
from app.bootstrap.rules_simulation import build_rules_simulation_review
from app.bootstrap.seed_prompts import load_prompt_assets, seed_prompt_versions
from app.modules.reviews.application.prompt_builder import (
    DEFAULT_BACKEND_V1_CHECKSUM,
    file_block_id,
)
from app.modules.reviews.infrastructure.llm.settings import LlmSettings, ModelPrice, ModelProfile
from app.modules.reviews.infrastructure.simulation_pins import SqlAlchemySimulationPinsSource
from tests.policy_snapshot_fakes import make_complete_execution_profile
from tests.portal_postgres import REPO_A, REPO_B, RULE_A, WS_A, Env
from tests.rules_simulation_fakes import (
    PASTED_PATH,
    FakeSimulationModels,
    pasted,
    running_simulation,
)
from tests.rules_simulation_postgres import SIMULATION, run_scenario, store_simulation

pytest_plugins = ("tests.portal_postgres",)

pytestmark = pytest.mark.integration

_REVIEW = Path(__file__).resolve().parents[1] / "review"
_LLM = LlmSettings(
    primary=ModelProfile(
        provider="router",
        base_url="https://router.test/v1",
        model="primary-model",
        context_window=100_000,
        max_output_tokens=1_000,
        price=ModelPrice(Decimal("1"), Decimal("2")),
        api_keys=("sk-test-1",),
    ),
    fallback=None,
)


async def _seed(factory: async_sessionmaker[Any]) -> None:
    """The packaged prompts, their newest versions active, and the default backend rules."""
    defaults = json.loads((_REVIEW / "rules" / "default-backend.v1.json").read_text("utf-8"))
    async with factory.begin() as session:
        await session.execute(text("UPDATE prompt_versions SET is_active = false, key = 'old'"))
        await seed_prompt_versions(session, load_prompt_assets(_REVIEW / "prompts"))
        await session.execute(
            text("UPDATE rule_versions SET rules = CAST(:rules AS jsonb), checksum = :checksum"),
            {"rules": json.dumps(defaults["rules"]), "checksum": DEFAULT_BACKEND_V1_CHECKSUM},
        )


async def _active(factory: async_sessionmaker[Any], key: str) -> Any:
    async with factory() as session:
        rows = await session.execute(
            text(
                "SELECT id, version, checksum, content FROM prompt_versions "
                "WHERE key = :key AND is_active"
            ),
            {"key": key},
        )
        return rows.one()


async def _execute(factory: async_sessionmaker[Any], sql: str, **values: Any) -> None:
    async with factory.begin() as session:
        await session.execute(text(sql), values)


def test_a_simulation_pins_what_a_new_run_of_the_repository_would(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await _seed(factory)
        review = await _active(factory, "review.system")
        verifier = await _active(factory, "review.verifier")
        conventions = await _active(factory, "review.conventions")

        pins = await SqlAlchemySimulationPinsSource(factory).load(REPO_A)

        assert pins is not None
        assert (pins.workspace_id, pins.provider) == (WS_A, "github")
        assert pins.system == review.content
        assert pins.rules[1].name == "Error Handling Standards"
        assert pins.service_defaults_rule_version_id == RULE_A
        assert pins.defaults_checksum == DEFAULT_BACKEND_V1_CHECKSUM
        bindings = pins.prompt_bindings
        assert bindings.is_complete
        assert (
            bindings.review_system_id,
            bindings.review_system_version,
            bindings.review_system_checksum,
        ) == (review.id, f"v{review.version}", review.checksum)
        assert (bindings.verifier_id, bindings.verifier_version) == (
            verifier.id,
            f"v{verifier.version}",
        )
        assert (bindings.conventions_id, bindings.conventions_checksum) == (
            conventions.id,
            conventions.checksum,
        )
        assert pins.binding.takes_snapshot_path

    run_scenario(portal_env, scenario)


def test_the_review_prompt_of_the_repository_wins_over_the_active_one(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await _seed(factory)
        await _execute(
            factory,
            "UPDATE repositories SET prompt_version_id = (SELECT id FROM prompt_versions "
            "WHERE key = 'review.system' AND version = 8) WHERE id = :id",
            id=REPO_A,
        )
        source = SqlAlchemySimulationPinsSource(factory)

        own, other = await source.load(REPO_A), await source.load(REPO_B)

        assert own is not None and other is not None
        active = await _active(factory, "review.system")
        assert own.prompt_bindings.review_system_version == "v8"
        assert other.prompt_bindings.review_system_version == f"v{active.version}" != "v8"

    run_scenario(portal_env, scenario)


@pytest.mark.parametrize(
    "missing",
    [
        "UPDATE rule_versions SET is_active = false",
        "UPDATE prompt_versions SET is_active = false WHERE key = 'review.system'",
        "UPDATE prompt_versions SET is_active = false WHERE key = 'review.verifier'",
        "UPDATE prompt_versions SET is_active = false WHERE key = 'review.conventions'",
    ],
    ids=["rules", "review-prompt", "verifier-prompt", "conventions-prompt"],
)
def test_a_repository_without_an_active_version_has_no_pins(portal_env: Env, missing: str) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await _seed(factory)
        await _execute(factory, missing)

        assert await SqlAlchemySimulationPinsSource(factory).load(REPO_A) is None

    run_scenario(portal_env, scenario)


async def _run_rows(factory: async_sessionmaker[Any]) -> tuple[int, ...]:
    async with factory() as session:
        counts = await session.execute(
            text(
                "SELECT (SELECT count(*) FROM runs), (SELECT count(*) FROM run_actions), "
                "(SELECT count(*) FROM context_manifests), (SELECT count(*) FROM findings), "
                "(SELECT count(*) FROM run_policy_snapshots)"
            )
        )
        return tuple(counts.one())


def test_the_composed_review_spends_as_a_simulation_and_calls_only_the_model(
    portal_env: Env,
) -> None:
    """The real prompts, gateway and verifier pass; every request of the client is recorded."""
    evidence = {"block_id": file_block_id(PASTED_PATH), "start_line": 2, "end_line": 2}
    models = FakeSimulationModels(
        [
            {
                "path": PASTED_PATH,
                "line": 2,
                "start_line": None,
                "severity": "high",
                "category": "security",
                "title": "Prints a secret",
                "body": "The rule forbids it.",
                "suggestion": None,
                "confidence": 0.9,
                "rule_name": ".review/rules.md",
                "evidence_refs": [evidence],
            }
        ]
    )
    simulation = dataclasses.replace(
        running_simulation(), id=SIMULATION, repository_id=REPO_A, created_at=datetime.now(UTC)
    )
    request = dataclasses.replace(
        pasted("import os\nprint(os.environ)\n", rules_md="Never print secrets.\n"),
        repository_id=REPO_A,
    )

    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await _seed(factory)
        await store_simulation(factory, SIMULATION)
        before = await _run_rows(factory)
        async with httpx.AsyncClient(transport=httpx.MockTransport(models.handle)) as client:
            review = build_rules_simulation_review(
                build_simulation_gateway(_LLM, client, factory),
                factory,
                execution_profile=make_complete_execution_profile(
                    "fast", review_model="primary-model", verifier_model="primary-model"
                ),
            )
            result = await review.execute(simulation, request)

        [finding] = result.findings
        assert (finding.path, finding.line, finding.rule_name) == (
            PASTED_PATH,
            2,
            ".review/rules.md",
        )
        assert {url.host for url in models.urls} == {"router.test"}
        assert await _run_rows(factory) == before
        async with factory() as session:
            spend = await session.execute(
                text(
                    "SELECT operation, run_id, rules_simulation_id, workspace_id "
                    "FROM usage_events ORDER BY created_at"
                )
            )
            assert [tuple(row) for row in spend] == [
                ("review", None, SIMULATION, WS_A),
                ("verification", None, SIMULATION, WS_A),
            ]

    run_scenario(portal_env, scenario)


def test_an_unknown_repository_has_no_pins(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        assert await SqlAlchemySimulationPinsSource(factory).load(UUID(int=9)) is None

    run_scenario(portal_env, scenario)
