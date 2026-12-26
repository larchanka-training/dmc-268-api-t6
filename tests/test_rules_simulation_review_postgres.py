"""The review of pasted code on PostgreSQL (#311 Part 3): its pins, its spend and no Run.

Opt-in: ``TEST_DATABASE_URL``. The packaged prompts and default rules are seeded as on a stand;
the model provider is an ``httpx.MockTransport``.
"""

from __future__ import annotations

import dataclasses
import json
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bootstrap.llm_gateway import build_simulation_gateway
from app.bootstrap.rules_simulation import build_rules_simulation_review
from app.modules.reviews.application.prompt_builder import DEFAULT_BACKEND_V1_CHECKSUM
from app.modules.reviews.infrastructure.simulation_pins import SqlAlchemySimulationPinsSource
from tests.policy_snapshot_fakes import make_complete_execution_profile
from tests.portal_postgres import REPO_A, REPO_B, RULE_A, WS_A, Env
from tests.prompt_assets_fakes import _packaged, _seed
from tests.review_prompt_fakes import REPO_ROOT
from tests.rules_simulation_fakes import (
    PASTED_PATH,
    FakeSimulationModels,
    pasted,
    pasted_finding,
)
from tests.rules_simulation_postgres import (
    LLM,
    SIMULATION,
    current_simulation,
    run_rows,
    run_scenario,
    store_simulation,
    usage_rows,
)

pytest_plugins = ("tests.portal_postgres",)

pytestmark = pytest.mark.integration

_DEACTIVATE = "UPDATE prompt_versions SET is_active = false WHERE key = '{}'"


async def _seed_stand(factory: async_sessionmaker[Any]) -> None:
    """The packaged prompts, their newest versions active, and the default backend rules."""
    await _seed(factory, _packaged())
    defaults = json.loads(
        (REPO_ROOT / "review" / "rules" / "default-backend.v1.json").read_text("utf-8")
    )
    await _execute(
        factory,
        "UPDATE rule_versions SET rules = CAST(:rules AS jsonb), checksum = :checksum",
        rules=json.dumps(defaults["rules"]),
        checksum=DEFAULT_BACKEND_V1_CHECKSUM,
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
        await _seed_stand(factory)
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
        await _seed_stand(factory)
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
    ("repository_id", "missing"),
    [
        (REPO_A, "UPDATE rule_versions SET is_active = false"),
        (REPO_A, _DEACTIVATE.format("review.system")),
        (REPO_A, _DEACTIVATE.format("review.verifier")),
        (REPO_A, _DEACTIVATE.format("review.conventions")),
        (UUID(int=9), "SELECT 1"),
    ],
    ids=["rules", "review-prompt", "verifier-prompt", "conventions-prompt", "unknown-repository"],
)
def test_a_repository_without_an_active_version_has_no_pins(
    portal_env: Env, repository_id: UUID, missing: str
) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await _seed_stand(factory)
        await _execute(factory, missing)

        assert await SqlAlchemySimulationPinsSource(factory).load(repository_id) is None

    run_scenario(portal_env, scenario)


def test_the_composed_review_spends_as_a_simulation_and_calls_only_the_model(
    portal_env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real prompts, gateway and verifier pass. A client of its own, as a GitHub adapter
    would have, reaches the network transport, which records the host and refuses."""
    others: list[str] = []

    async def refuse(self: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        others.append(request.url.host)
        raise httpx.ConnectError("no network in this test")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    models = FakeSimulationModels([pasted_finding(2, rule_name=".review/rules.md")])
    request = dataclasses.replace(
        pasted("import os\nprint(os.environ)\n", rules_md="Never print secrets.\n"),
        repository_id=REPO_A,
    )

    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await _seed_stand(factory)
        await store_simulation(factory, SIMULATION)
        before = await run_rows(factory)
        async with httpx.AsyncClient(transport=httpx.MockTransport(models.handle)) as client:
            review = build_rules_simulation_review(
                build_simulation_gateway(LLM, client, factory),
                factory,
                execution_profile=make_complete_execution_profile(
                    "fast", review_model="primary-model", verifier_model="primary-model"
                ),
            )
            result = await review.execute(current_simulation(), request)

        [finding] = result.findings
        assert (finding.path, finding.line, finding.rule_name) == (
            PASTED_PATH,
            2,
            ".review/rules.md",
        )
        assert ({url.host for url in models.urls}, others) == ({"router.test"}, [])
        assert await run_rows(factory) == before
        assert [row[:4] for row in await usage_rows(factory)] == [
            (None, SIMULATION, WS_A, "review"),
            (None, SIMULATION, WS_A, "verification"),
        ]

    run_scenario(portal_env, scenario)
