"""PostgreSQL integration tests for RunSession.policyDiagnostic (#204)."""

from __future__ import annotations

import asyncio
import json
import os
import selectors
from collections.abc import Iterator
from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.main import app, get_run_repository
from app.modules.auth.application.scope import AuthScope
from app.modules.repositories.application.rules_status import RulesDiagnostic
from app.modules.reviews.api.dtos import RulesDiagnosticDto
from app.modules.reviews.application.policy_errors import PolicyError
from app.modules.reviews.application.review_ignore import parse_review_ignore
from app.modules.reviews.infrastructure.run_repository import SqlAlchemyRunRepository
from tests.portal_postgres import NOW, RUN_ATTEMPTED, RUN_DONE, WS_A, Env, portal_schema
from tests.portal_test_client import authenticated_test_client as TestClient

pytestmark = pytest.mark.integration

_ACTION_POLICY = UUID("00000000-0000-4000-8000-000000004201")
_BASE_SHA = "b" * 40


@pytest.fixture
def policy_diag_env() -> Iterator[Env]:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip("set TEST_DATABASE_URL to run PostgreSQL integration tests")
    with portal_schema(database_url, None) as env:
        yield env


def test_run_list_and_detail_expose_policy_diagnostic_for_policy_failed_run_only(
    policy_diag_env: Env,
) -> None:
    rules_md = "# Rules\n\n```review-ignore\nbad[mask\n```\n"
    with pytest.raises(PolicyError) as exc_info:
        parse_review_ignore(rules_md, policy_base_sha=_BASE_SHA)
    policy_error = exc_info.value
    expected_wire = RulesDiagnosticDto.model_validate(
        RulesDiagnostic.from_error(policy_error, provider="github"),
        from_attributes=True,
    ).model_dump(by_alias=True)

    async def seed() -> None:
        engine = policy_diag_env.engine()
        factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with factory.begin() as session:
                await session.execute(
                    text(
                        "UPDATE runs SET state = 'failed', error_code = :code, "
                        "error_message = :message, finished_at = :finished_at WHERE id = :id"
                    ),
                    {
                        "id": RUN_ATTEMPTED,
                        "code": policy_error.code.value,
                        "message": policy_error.message,
                        "finished_at": NOW,
                    },
                )
                await session.execute(
                    text(
                        "INSERT INTO run_actions (id, run_id, index, tool, request, response, "
                        "started_at, duration_ms) VALUES (:id, :run_id, 0, 'policy.load', "
                        "CAST(:req AS jsonb), CAST(:resp AS jsonb), :started_at, 12)"
                    ),
                    {
                        "id": _ACTION_POLICY,
                        "run_id": RUN_ATTEMPTED,
                        "req": json.dumps({"base_sha": _BASE_SHA}),
                        "resp": json.dumps(
                            {
                                "error": {
                                    "type": "PolicyError",
                                    "message": str(policy_error),
                                    "diagnostic": policy_error.diagnostic(),
                                }
                            }
                        ),
                        "started_at": NOW - timedelta(seconds=1),
                    },
                )
        finally:
            await engine.dispose()

    asyncio.run(seed(), loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()))

    engine = policy_diag_env.engine()
    factory = async_sessionmaker(engine, expire_on_commit=False)
    repository = SqlAlchemyRunRepository(factory, scope=AuthScope(42, (WS_A,)))
    app.dependency_overrides[get_run_repository] = lambda: repository
    try:
        client = TestClient(app)
        listed = client.get("/api/runs")
        failed_detail = client.get(f"/api/runs/{RUN_ATTEMPTED}")
        succeeded_detail = client.get(f"/api/runs/{RUN_DONE}")
    finally:
        app.dependency_overrides.clear()
        asyncio.run(
            engine.dispose(),
            loop_factory=lambda: asyncio.SelectorEventLoop(selectors.SelectSelector()),
        )

    assert listed.status_code == 200
    assert failed_detail.status_code == 200
    assert succeeded_detail.status_code == 200

    by_id = {item["id"]: item for item in listed.json()["items"]}
    assert by_id[str(RUN_ATTEMPTED)]["policyDiagnostic"] == expected_wire
    assert failed_detail.json()["policyDiagnostic"] == expected_wire
    assert by_id[str(RUN_DONE)]["policyDiagnostic"] is None
    assert succeeded_detail.json()["policyDiagnostic"] is None
