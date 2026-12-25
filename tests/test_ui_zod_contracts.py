"""Verify serialized review API responses against UI-generated JSON Schemas."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from jsonschema import Draft202012Validator

from app.common.domain.run_enums import Engine, RunStatus
from app.main import app, get_run_repository
from app.modules.reviews.application.get_run import FindingView, RunReview
from app.modules.reviews.application.get_run_actions import RunAction, RunActionResponse
from app.modules.reviews.application.get_run_comments import PublishedComment
from app.modules.reviews.application.list_runs import RunCursor, RunListItem, RunUsage
from app.modules.reviews.application.policy_errors import PolicyDiagnostic
from tests.portal_test_client import authenticated_test_client as TestClient

CONTRACTS_PATH = Path(__file__).parent / "fixtures" / "ui_zod_contracts.json"
RUN_ID = UUID("11111111-1111-4111-8111-111111111111")
UI_CONTRACT_COMMIT = "c0d77d3f5a4941c78178763312e7aa15a588e927"


# Where a Run came from, as the shared RunSession contract must carry it (#112).
RUN_ORIGIN_CASES = [
    pytest.param({"trigger": "webhook"}, id="webhook"),
    pytest.param({"trigger": "rerun"}, id="rerun"),
    pytest.param(
        {"trigger": "rerun", "status": RunStatus.QUEUED, "started_at": None, "finished_at": None},
        id="not-started",
    ),
    # The same instant as the fixture, as a database session outside UTC returns it.
    pytest.param(
        {
            "trigger": "webhook",
            "created_at": datetime(2026, 9, 25, 1, 59, 30, tzinfo=timezone(timedelta(hours=2))),
        },
        id="non-utc-session",
    ),
]


class ContractRepository:
    # Field overrides for the fixture run; a plain attribute keeps the class usable as a dependency.
    run_changes: dict[str, Any] = {}

    async def run_updated_at(self, run_id: UUID) -> datetime | None:
        return datetime(2026, 9, 25, 0, 1, tzinfo=UTC) if run_id == RUN_ID else None

    async def get_run(self, run_id: UUID) -> RunListItem | None:
        if run_id != RUN_ID:
            return None
        item = RunListItem(
            provider="github",
            id=RUN_ID,
            status=RunStatus.SUCCEEDED,
            engine=Engine.FAST,
            attempt=0,
            cancel_requested=False,
            started_at=datetime(2026, 9, 25, tzinfo=UTC),
            finished_at=datetime(2026, 9, 25, 0, 1, tzinfo=UTC),
            error_code=None,
            model="gpt-test",
            action_count=1,
            repo="org/repo",
            number=1,
            title="Contract fixture",
            url="https://example.test/pr/1",
            head_sha="a" * 40,
            created_at=datetime(2026, 9, 24, 23, 59, 30, tzinfo=UTC),
            trigger="webhook",
            usage=RunUsage(tokens_in=1200, tokens_out=300, cost_usd=Decimal("0.02")),
            triggered_by=None,
            summary_only=False,
        )
        return replace(item, **self.run_changes)

    async def list_runs(
        self,
        *,
        status: str | None,
        repository: str | None,
        cursor: RunCursor | None,
        limit: int,
    ) -> list[RunListItem]:
        item = await self.get_run(RUN_ID)
        assert item is not None
        return [item]

    async def get_run_review(self, run_id: UUID) -> RunReview | None:
        if run_id != RUN_ID:
            return None
        comments = await self.get_published_comments(run_id)
        assert comments is not None
        return RunReview(
            author="octocat",
            head_ref="feature",
            base_ref="main",
            findings=[
                FindingView(comment=comment, side="RIGHT", suggestion=None, confidence=0.8)
                for comment in comments
            ],
            summary={"problem": "One bug.", "done_well": "Clear names.", "effort": "small"},
            usage_calls=1,
        )

    async def get_run_actions(self, run_id: UUID) -> list[RunAction] | None:
        if run_id != RUN_ID:
            return None
        return [
            RunAction(
                id=UUID("22222222-2222-4222-8222-222222222222"),
                run_id=RUN_ID,
                index=0,
                tool="review",
                request={"prompt": "review"},
                response={"ok": True},
                response_ref=None,
                started_at=datetime(2026, 9, 25, tzinfo=UTC),
                duration_ms=10,
            )
        ]

    async def get_run_action_response(self, run_id: UUID, index: int) -> RunActionResponse | None:
        return None

    async def get_published_comments(self, run_id: UUID) -> list[PublishedComment] | None:
        if run_id != RUN_ID:
            return None
        return [
            PublishedComment(
                id=UUID("33333333-3333-4333-8333-333333333333"),
                file="app/service.py",
                old_line=None,
                new_line=23,
                end_line=25,
                severity="high",
                category="correctness",
                title="Contract fixture",
                body="The API response must follow the UI contract.",
                rule_name="contract",
                created_at=datetime(2026, 9, 25, tzinfo=UTC),
            )
        ]


def _generated_schemas() -> dict[str, Any]:
    contracts = json.loads(CONTRACTS_PATH.read_text())
    assert contracts["provenance"]["commit"] == UI_CONTRACT_COMMIT
    schemas: dict[str, Any] = contracts["schemas"]
    return schemas


def _without_pending_run_fields(payload: dict[str, Any]) -> dict[str, Any]:
    # The pinned UI snapshot does not know policyDiagnostic (#204) yet; the rest still matches.
    return {key: value for key, value in payload.items() if key != "policyDiagnostic"}


def _without_pending_list_fields(page: dict[str, Any]) -> dict[str, Any]:
    return {
        **page,
        "items": [_without_pending_run_fields(item) for item in page["items"]],
    }


def test_api_responses_validate_against_json_schema_generated_from_ui_zod() -> None:
    repository = ContractRepository()
    app.dependency_overrides[get_run_repository] = lambda: repository
    try:
        client = TestClient(app)
        # GET /api/runs/{id} returns RunDetail (api#20 D3); list items are RunSession.
        run_list_page = client.get("/api/runs")
        run_detail = client.get(f"/api/runs/{RUN_ID}")
        run_actions = client.get(f"/api/runs/{RUN_ID}/actions")
        review_comments = client.get(f"/api/runs/{RUN_ID}/comments")
    finally:
        app.dependency_overrides.clear()

    assert run_list_page.status_code == 200
    assert run_detail.status_code == 200
    assert run_actions.status_code == 200
    assert review_comments.status_code == 200

    listed_body = run_list_page.json()
    detail_body = run_detail.json()
    assert listed_body["items"][0]["policyDiagnostic"] is None
    assert detail_body["policyDiagnostic"] is None

    schemas = _generated_schemas()
    Draft202012Validator(schemas["runListPage"]).validate(_without_pending_list_fields(listed_body))
    Draft202012Validator(schemas["runSession"]).validate(
        _without_pending_run_fields(listed_body["items"][0])
    )
    Draft202012Validator(schemas["runDetail"]).validate(_without_pending_run_fields(detail_body))
    assert detail_body["findings"]
    Draft202012Validator(schemas["findingView"]).validate(detail_body["findings"][0])
    Draft202012Validator(schemas["runAction"]).validate(run_actions.json()[0])
    Draft202012Validator(schemas["reviewComment"]).validate(review_comments.json()[0])


def run_origin_responses(run_changes: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """The list page and the detail of the fixture run, with its origin fields checked."""
    repository = ContractRepository()
    repository.run_changes = run_changes
    app.dependency_overrides[get_run_repository] = lambda: repository
    try:
        client = TestClient(app)
        listed: dict[str, Any] = client.get("/api/runs").json()
        detail: dict[str, Any] = client.get(f"/api/runs/{RUN_ID}").json()
    finally:
        app.dependency_overrides.clear()
    for run in (listed["items"][0], detail):
        assert run["trigger"] == run_changes["trigger"]
        assert run["createdAt"] == "2026-09-24T23:59:30Z"
        if "started_at" in run_changes:
            assert run["startedAt"] is None
    return listed, detail


@pytest.mark.parametrize("run_changes", RUN_ORIGIN_CASES)
def test_run_origin_validates_against_json_schema_generated_from_ui_zod(
    run_changes: dict[str, Any],
) -> None:
    listed, detail = run_origin_responses(run_changes)

    schemas = _generated_schemas()
    Draft202012Validator(schemas["runListPage"]).validate(_without_pending_list_fields(listed))
    Draft202012Validator(schemas["runDetail"]).validate(_without_pending_run_fields(detail))
    Draft202012Validator(schemas["runSession"]).validate(
        _without_pending_run_fields(listed["items"][0])
    )


def test_run_policy_diagnostic_validates_against_ui_zod_schema() -> None:
    diagnostic = PolicyDiagnostic(
        code="policy_ignore_pattern_invalid",
        message=(
            "The review-ignore block has a mask that is not allowed. "
            "Where: file `.review/rules.md`, line 3, column 1, mask `bad[mask`."
        ),
        line=3,
        column=1,
        retryable=False,
        pattern_index=0,
        excerpt="bad[mask",
    )
    repository = ContractRepository()
    repository.run_changes = {
        "status": RunStatus.FAILED,
        "error_code": "policy_ignore_pattern_invalid",
        "policy_diagnostic": diagnostic,
    }
    app.dependency_overrides[get_run_repository] = lambda: repository
    try:
        client = TestClient(app)
        listed = client.get("/api/runs").json()
        detail = client.get(f"/api/runs/{RUN_ID}").json()
    finally:
        app.dependency_overrides.clear()

    schemas = _generated_schemas()
    Draft202012Validator(schemas["runListPage"]).validate(_without_pending_list_fields(listed))
    Draft202012Validator(schemas["runSession"]).validate(
        _without_pending_run_fields(listed["items"][0])
    )
    Draft202012Validator(schemas["runDetail"]).validate(_without_pending_run_fields(detail))
    assert listed["items"][0]["policyDiagnostic"] == detail["policyDiagnostic"]
    assert detail["policyDiagnostic"] == {
        "code": "policy_ignore_pattern_invalid",
        "message": diagnostic.message,
        "line": 3,
        "column": 1,
        "retryable": False,
        "patternIndex": 0,
        "excerpt": "bad[mask",
    }
