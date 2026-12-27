"""Keep contracts/openapi.yaml in step with the FastAPI app and the UI Zod contract."""

from __future__ import annotations

import copy
import json
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Self, TypeAliasType, get_args
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from openapi_spec_validator import OpenAPIV31SpecValidator, validate

from app.bootstrap.reviews_api import (
    get_cancel_run,
    get_pull_requests,
    get_repository_settings,
    get_rerun_uow_factory,
    get_rules_status,
    get_run_publisher,
)
from app.common.application.github_repository_name import REPOSITORY_FULL_NAME_MAX_LENGTH
from app.common.infrastructure.db.enums import (
    Engine,
    FindingCategory,
    FindingSeverity,
    FindingSide,
    RunState,
)
from app.common.infrastructure.db.enums import SeverityThreshold as StoredSeverityThreshold
from app.common.infrastructure.db.enums import WaitForCi as StoredWaitForCi
from app.main import (
    app,
    get_file_blob_cache,
    get_run_event_hub,
    get_run_repository,
)
from app.modules.code_index.domain.enums import PurgeReason, RagIndexStatus
from app.modules.code_index.domain.rag_index import RagIndex
from app.modules.repositories.application.repository_enums import (
    RepositoryEngine,
    ReviewEvent,
    SeverityThreshold,
    WaitForCi,
)
from app.modules.repositories.application.repository_settings import (
    RepositorySettings,
    RepositorySettingsChange,
)
from app.modules.repositories.application.rules_status import (
    GetRulesStatus,
    RulesDocumentPath,
)
from app.modules.reviews.application.cancel_run import CancelRequestResult, CancelRun
from app.modules.reviews.application.diff_map import DiffSide
from app.modules.reviews.application.finding_side import Side
from app.modules.reviews.application.get_metrics_summary import MetricsRange
from app.modules.reviews.application.get_run_actions import RunActionResponse
from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.get_run_file_lines import (
    BlobCacheEntry,
    BlobCacheKey,
    BlobCacheStatus,
)
from app.modules.reviews.application.list_pulls import LatestRunRow, PullRequestRow
from app.modules.reviews.application.list_runs import RunCursor, RunListItem
from app.modules.reviews.application.policy_snapshot import RULES_DOCUMENT_PATH
from app.modules.reviews.application.rerun_run import RerunFacts
from app.modules.reviews.application.review_output import Category, Effort, Severity
from app.modules.reviews.application.run_events import RunUpdated
from app.modules.reviews.application.run_trigger import RunTrigger
from app.modules.reviews.application.try_enqueue_webhook_run import (
    CandidateMiss,
    PendingRunMessage,
    RunInsertCandidate,
)
from app.modules.reviews.application.verdict import SeverityThresholdValue, Verdict
from tests.openapi_contract import (
    CHECKED_AT,
    HTTP_METHODS,
    REPOSITORY_ID,
    SPEC_PATH,
    UI_ZOD_COMPONENTS,
    ContractRulesStatus,
    _components,
    _escape,
    _load_spec,
    _operations,
    _spec,
    _validator_at,
    _validator_for,
)
from tests.portal_test_client import authenticated_test_client
from tests.test_branch_patterns import INVALID_BRANCH_PATTERNS
from tests.test_rerun_origin import facts as rerun_facts
from tests.test_ui_zod_contracts import (
    RUN_ID,
    RUN_ORIGIN_CASES,
    ContractRepository,
    _generated_schemas,
    run_origin_responses,
)

# api#20 D9: the webhook receiver and the liveness probe are not part of the browser API.
EXCLUDED_APP_PATHS = frozenset(
    {
        "/healthcheck",
        "/webhooks/github",
        "/webhooks/gitlab/{installationId}",
        "/webhooks/bitbucket/{installation_id}/{repository_id}",
    }
)
# z.int() exports the safe-integer range as its bounds; the spec leaves such integers unbounded.
ZOD_SAFE_INTEGER = 2**53 - 1
# Keywords that make a schema typed; a schema with none of them accepts any JSON value, null too.
TYPED_KEYWORDS = frozenset({"type", "properties", "items", "enum", "const", "anyOf", "oneOf"})
UNKNOWN_RUN_ID = UUID("99999999-9999-4999-8999-999999999999")
EXPIRED_PATH = "expired.py"
RUN_URL = f"/api/runs/{RUN_ID}"
ORIGIN_CHANGED_RUN_ID = UUID(int=169)
CONFLICT_RUN_ID = UUID("88888888-8888-4888-8888-888888888888")
NOT_CONFIGURED_RUN_ID = UUID("77777777-7777-4777-8777-777777777777")
# PATCH /api/repos/{id} bodies the API rejects with 422 (#149, #145); the PostgreSQL API test
# reuses them.
INVALID_REVIEW_SETTINGS: dict[str, dict[str, object]] = {
    **{
        f"branch-filter-{name}": {"branchFilter": [pattern]}
        for name, pattern in INVALID_BRANCH_PATTERNS.items()
    },
    "branch-filter-21-patterns": {"branchFilter": [f"release/{number}" for number in range(21)]},
    "branch-filter-duplicates": {"branchFilter": ["main", "main"]},
    "branch-filter-null": {"branchFilter": None},
    "branch-filter-not-a-list": {"branchFilter": "main"},
    "severity-threshold-unknown": {"severityThreshold": "high"},
    "severity-threshold-null": {"severityThreshold": None},
    "installation-available": {"installationAvailable": True},
    "rag-enabled-null": {"ragEnabled": None},
    "rag-index": {
        "ragIndex": {
            "status": "ready",
            "indexedCommitSha": "a" * 40,
            "indexedAt": "2026-10-16T09:30:00Z",
            "fileCount": 1,
            "symbolCount": 1,
            "lastErrorCode": None,
        }
    },
}


class OpenApiContractRepository(ContractRepository):
    """The UI contract fixture, extended to every implemented run endpoint."""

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
        return [item, item]

    async def request_cancel(self, run_id: UUID) -> CancelRequestResult:
        return CancelRequestResult(found=run_id == RUN_ID, changed=False)

    async def get_run_action_response(self, run_id: UUID, index: int) -> RunActionResponse | None:
        if run_id != RUN_ID or index != 0:
            return None
        return RunActionResponse(response={"ok": True})

    async def get_run_diff(self, run_id: UUID) -> list[DiffSnapshot] | None:
        if run_id != RUN_ID:
            return None
        patch = "diff --git a/app/service.py b/app/service.py\n@@ -1 +1 @@\n-old\n+new\n"
        return [
            DiffSnapshot(filename="app/service.py", patch=patch),
            DiffSnapshot(filename="uv.lock", patch=None),
        ]

    async def get_run_file_key(self, run_id: UUID, path: str) -> BlobCacheKey | None:
        if run_id != RUN_ID:
            return None
        return BlobCacheKey(
            repository_id=REPOSITORY_ID,
            blob_sha=("e" if path == EXPIRED_PATH else "a") * 40,
        )

    async def load_rerun_facts(self, run_id: UUID) -> RerunFacts | None:
        value = rerun_facts()
        if run_id == CONFLICT_RUN_ID:
            return replace(value, active_run=True)
        if run_id == ORIGIN_CHANGED_RUN_ID:
            return replace(value, origin=replace(value.origin, installation_id=None))
        if run_id == NOT_CONFIGURED_RUN_ID:
            return replace(value, candidate=CandidateMiss.MISSING_RULES)
        if run_id != RUN_ID:
            return None
        return value

    async def insert_rerun(
        self, candidate: RunInsertCandidate, code_change_id: UUID, now: datetime
    ) -> PendingRunMessage:
        return PendingRunMessage(
            run_id=RUN_ID,
            workspace_id=REPOSITORY_ID,
            installation_id=17,
            repository_id=REPOSITORY_ID,
            repository_external_id=101,
            repository_full_name="org/repo",
            pr_number=1,
            head_sha="a" * 40,
            base_sha="b" * 40,
            base_ref="main",
            engine="fast",
            rule_version_id=REPOSITORY_ID,
            prompt_version_id=REPOSITORY_ID,
            attempt=1,
            requested_at=now,
        )

    async def mark_rerun_published(self, run_id: UUID, now: datetime) -> None:
        return None

    @property
    def runs(self) -> OpenApiContractRepository:
        return self

    @property
    def repository(self) -> OpenApiContractRepository:
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


REPOSITORY = RepositorySettings(
    provider="github",
    id=REPOSITORY_ID,
    full_name="org/repo",
    url="https://github.test/org/repo",
    default_branch="main",
    enabled=True,
    default_engine="fast",
    wait_for_ci="auto",
    max_comments=10,
    review_event="COMMENT",
    branch_filter=(),
    severity_threshold="all",
    installation_available=True,
    rag_enabled=False,
    rag_index=RagIndex(RagIndexStatus.DISABLED, None, None, 0, 0, None),
    pr_description_badge=False,
    skip_title_keywords=(),
)


class ContractRepositories:
    """Repository settings store and its unit of work."""

    def __init__(self) -> None:
        self.item = REPOSITORY

    @property
    def repositories(self) -> ContractRepositories:
        return self

    @property
    def index_purger(self) -> ContractRepositories:
        return self

    async def purge(self, repository_id: UUID, reason: PurgeReason) -> None:
        return None

    @property
    def index_enabler(self) -> ContractRepositories:
        return self

    async def enable(self, repository_id: UUID) -> None:
        return None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None

    async def list_repositories(self) -> list[RepositorySettings]:
        return [self.item]

    async def get_repository(self, repository_id: UUID) -> RepositorySettings | None:
        return self.item if repository_id == REPOSITORY_ID else None

    async def update_repository(
        self, repository_id: UUID, change: RepositorySettingsChange
    ) -> RepositorySettings | None:
        if repository_id != REPOSITORY_ID:
            return None
        values = {key: value for key, value in vars(change).items() if value is not None}
        self.item = replace(self.item, **values)
        if change.rag_enabled is not None:
            # As the store reads it for a repository without a state row (#145).
            status = RagIndexStatus.EMPTY if change.rag_enabled else RagIndexStatus.DISABLED
            self.item = replace(self.item, rag_index=RagIndex(status, None, None, 0, 0, None))
        return self.item


class ContractPulls:
    async def list_pulls(
        self, repository_id: UUID, *, state: str, cursor: RunCursor | None, limit: int
    ) -> list[PullRequestRow] | None:
        if repository_id != REPOSITORY_ID:
            return None
        updated_at = datetime(2026, 9, 25, tzinfo=UTC)
        return [
            PullRequestRow(
                id=REPOSITORY_ID,
                number=1,
                title="Contract fixture",
                url="https://example.test/pr/1",
                author="octocat",
                head_sha="a" * 40,
                updated_at=updated_at,
                latest_run=LatestRunRow(RUN_ID, "succeeded", False, ("high",)),
            ),
            PullRequestRow(
                id=UNKNOWN_RUN_ID,
                number=2,
                title="Never reviewed",
                url="https://example.test/pr/2",
                author=None,
                head_sha="b" * 40,
                updated_at=updated_at,
                latest_run=None,
            ),
        ][:limit]


class ContractBlobCache:
    async def get(self, key: BlobCacheKey) -> BlobCacheEntry:
        if key.blob_sha == "e" * 40:
            return BlobCacheEntry(status=BlobCacheStatus.EXPIRED, content=None)
        return BlobCacheEntry(status=BlobCacheStatus.HIT, content="one\ntwo\nthree\n")


class OneEventHub:
    """Ends the stream after one update so the test client can read the whole body."""

    @asynccontextmanager
    async def subscribe(self) -> AsyncIterator[AsyncIterator[RunUpdated]]:
        async def events() -> AsyncIterator[RunUpdated]:
            yield RunUpdated(run_id=RUN_ID, status="running")

        yield events()


@pytest.fixture
def client() -> Iterator[TestClient]:
    repository = OpenApiContractRepository()
    blob_cache = ContractBlobCache()
    repositories = ContractRepositories()
    pulls = ContractPulls()
    rules_status = ContractRulesStatus()
    app.dependency_overrides[get_run_repository] = lambda: repository
    app.dependency_overrides[get_rules_status] = lambda: GetRulesStatus(
        lambda: rules_status, now=lambda: CHECKED_AT
    )
    app.dependency_overrides[get_file_blob_cache] = lambda: blob_cache
    app.dependency_overrides[get_repository_settings] = lambda: lambda: repositories
    app.dependency_overrides[get_rerun_uow_factory] = lambda: lambda: repository
    app.dependency_overrides[get_pull_requests] = lambda: pulls
    app.dependency_overrides[get_run_publisher] = lambda: None
    app.dependency_overrides[get_cancel_run] = lambda: CancelRun(uow_factory=lambda: repository)
    try:
        yield authenticated_test_client(app)
    finally:
        app.dependency_overrides.clear()


def test_document_is_valid_openapi_3_1() -> None:
    spec, base_uri = _load_spec()

    assert str(spec["openapi"]).startswith("3.1.")
    validate(spec, base_uri=base_uri, cls=OpenAPIV31SpecValidator)


def test_spec_operations_match_the_app_routes() -> None:
    app_paths = app.openapi()["paths"]
    assert app_paths.keys() >= EXCLUDED_APP_PATHS
    assert EXCLUDED_APP_PATHS.isdisjoint(_spec()["paths"])

    app_operations = set(
        _operations(
            {path: item for path, item in app_paths.items() if path not in EXCLUDED_APP_PATHS}
        )
    )
    spec_operations = _operations(_spec()["paths"])
    planned = {key for key, operation in spec_operations.items() if operation.get("x-status")}
    implemented = spec_operations.keys() - planned

    assert app_operations - spec_operations.keys() == set(), "app routes missing from the spec"
    assert implemented - app_operations == set(), "spec operations missing from the app"
    assert planned & app_operations == set(), "implemented operations still marked planned"


def test_every_operation_declares_its_service_and_plan() -> None:
    for (method, path), operation in _operations(_spec()["paths"]).items():
        where = f"{method.upper()} {path}"
        service = "auth-api" if path.startswith("/api/auth/") else "portal-api"

        assert operation.get("operationId"), where
        assert operation.get("tags"), where
        assert operation.get("x-service") == service, where
        assert operation.get("x-status") in {None, "planned"}, where
        if operation.get("x-status") == "planned":
            assert "x-issue" in operation or "x-note" in operation, where


@pytest.mark.parametrize(
    ("method", "spec_path", "url", "status"),
    [
        pytest.param("get", "/api/runs", "/api/runs?limit=1", "200", id="list-runs"),
        pytest.param(
            "get",
            "/api/runs/{run_id}",
            RUN_URL,
            "200",
            id="run-detail",
        ),
        pytest.param("post", "/api/runs/{run_id}/cancel", f"{RUN_URL}/cancel", "200", id="cancel"),
        pytest.param(
            "get", "/api/runs/{run_id}/comments", f"{RUN_URL}/comments", "200", id="comments"
        ),
        pytest.param(
            "get", "/api/runs/{run_id}/actions", f"{RUN_URL}/actions", "200", id="actions"
        ),
        pytest.param(
            "get",
            "/api/runs/{run_id}/actions/{index}/response",
            f"{RUN_URL}/actions/0/response",
            "200",
            id="action-response",
        ),
        pytest.param("get", "/api/runs/{run_id}/diff", f"{RUN_URL}/diff", "200", id="diff"),
        pytest.param(
            "get",
            "/api/runs/{run_id}/files",
            f"{RUN_URL}/files?path=app/service.py&limit=2",
            "200",
            id="file-slice",
        ),
        pytest.param(
            "get", "/api/runs/{run_id}", f"/api/runs/{UNKNOWN_RUN_ID}", "404", id="run-not-found"
        ),
        pytest.param(
            "get",
            "/api/runs/{run_id}/files",
            f"{RUN_URL}/files?path={EXPIRED_PATH}",
            "410",
            id="file-expired",
        ),
        pytest.param("get", "/api/runs", "/api/runs?limit=0", "422", id="invalid-limit"),
        pytest.param("post", "/api/runs/{run_id}/rerun", f"{RUN_URL}/rerun", "202", id="rerun"),
        pytest.param(
            "post",
            "/api/runs/{run_id}/rerun",
            f"/api/runs/{CONFLICT_RUN_ID}/rerun",
            "409",
            id="rerun-conflict",
        ),
        pytest.param("get", "/api/repos", "/api/repos", "200", id="repositories"),
        pytest.param(
            "get", "/api/repos/{repo_id}", f"/api/repos/{REPOSITORY_ID}", "200", id="repository"
        ),
        pytest.param(
            "get",
            "/api/repos/{repo_id}",
            f"/api/repos/{UNKNOWN_RUN_ID}",
            "404",
            id="repository-not-found",
        ),
        pytest.param(
            "get",
            "/api/repos/{repo_id}/pulls",
            f"/api/repos/{REPOSITORY_ID}/pulls?state=all",
            "200",
            id="pulls",
        ),
        pytest.param(
            "get",
            "/api/repos/{repo_id}/rules-status",
            f"/api/repos/{REPOSITORY_ID}/rules-status",
            "200",
            id="rules-status",
        ),
        pytest.param(
            "get",
            "/api/repos/{repo_id}/rules-status",
            f"/api/repos/{UNKNOWN_RUN_ID}/rules-status",
            "404",
            id="rules-status-not-found",
        ),
        pytest.param("get", "/api/runs", "/api/runs?cursor=not-a-cursor", "422", id="bad-cursor"),
    ],
)
def test_app_responses_validate_against_the_declared_schema(
    client: TestClient, method: str, spec_path: str, url: str, status: str
) -> None:
    response = client.request(method.upper(), url)

    assert response.status_code == int(status)
    _validator_for(method, spec_path, status).validate(response.json())


def test_rerun_not_configured_response_validates_against_declared_schema(
    client: TestClient,
) -> None:
    response = client.post(f"/api/runs/{NOT_CONFIGURED_RUN_ID}/rerun")

    assert response.status_code == 422
    assert response.json() == {"detail": "the repository has no active rule or prompt version"}
    _validator_for("post", "/api/runs/{run_id}/rerun", "422").validate(response.json())


def test_rerun_invalid_uuid_response_validates_against_declared_schema(client: TestClient) -> None:
    response = client.post("/api/runs/not-a-uuid/rerun")

    assert response.status_code == 422
    detail = response.json()["detail"]
    assert isinstance(detail, list)
    assert len(detail) == 1
    assert detail[0]["type"] == "uuid_parsing"
    assert detail[0]["loc"] == ["path", "run_id"]
    assert detail[0]["input"] == "not-a-uuid"
    assert detail[0]["msg"].startswith("Input should be a valid UUID")
    assert "ctx" in detail[0]
    _validator_for("post", "/api/runs/{run_id}/rerun", "422").validate(response.json())


def test_stream_events_validate_against_the_declared_event_schema() -> None:
    app.dependency_overrides[get_run_event_hub] = OneEventHub
    app.dependency_overrides[get_run_repository] = OpenApiContractRepository
    try:
        response = authenticated_test_client(app).get("/api/stream")
    finally:
        app.dependency_overrides.clear()
    # Comment frames (`: keepalive`) carry no event; every other frame is a field per line.
    frames = [frame for frame in response.text.split("\n\n") if frame and frame[0] != ":"]
    fields = dict(line.split(": ", 1) for line in frames[0].split("\n"))
    media_type = _escape("text/event-stream")
    pointer = f"/paths/{_escape('/api/stream')}/get/responses/200/content/{media_type}"

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert len(frames) == 1
    assert fields.keys() == {"id", "event", "data"}
    assert fields["event"] == "run.updated"
    assert fields["id"].isdecimal()
    _validator_at(f"{pointer}/x-events/run.updated").validate(json.loads(fields["data"]))


def test_stream_declares_run_step_beside_the_status_event() -> None:
    operation = _spec()["paths"]["/api/stream"]["get"]
    content = operation["responses"]["200"]["content"]["text/event-stream"]
    events = content["x-events"]

    assert set(events) == {"run.updated", "run.step"}
    assert events["run.step"] == {"$ref": "#/components/schemas/RunStepEvent"}

    description = operation["description"]
    assert "`run.updated` is the status event" in description
    assert "`run.step` is not replayed and has no `id:` line" in description

    app_description = app.openapi()["paths"]["/api/stream"]["get"]["description"]
    assert "Each event carries an id" not in app_description
    assert "Only `run.updated` is id-addressed and replayed" in app_description
    assert "`run.step` has no id and is not replayed" in app_description

    media_type = _escape("text/event-stream")
    pointer = (
        f"/paths/{_escape('/api/stream')}/get/responses/200/content/{media_type}/x-events/run.step"
    )
    step: dict[str, Any] = {
        "runId": "11111111-1111-4111-8111-111111111111",
        "tool": "llm.call",
        "index": 0,
        "ok": True,
        "startedAt": "2026-10-12T09:00:00Z",
        "durationMs": 12,
        "attempt": 1,
        "llmOperation": "review",
    }
    _validator_at(pointer).validate(step)

    with pytest.raises(ValidationError):
        _validator_at(pointer).validate({**step, "status": "running"})
    without_tool = {key: value for key, value in step.items() if key != "tool"}
    with pytest.raises(ValidationError):
        _validator_at(pointer).validate(without_tool)
    without_attempt = {key: value for key, value in step.items() if key != "attempt"}
    with pytest.raises(ValidationError):
        _validator_at(pointer).validate(without_attempt)
    with pytest.raises(ValidationError):
        _validator_at(pointer).validate({**step, "attempt": 0})
    non_llm = {key: value for key, value in step.items() if key != "llmOperation"}
    _validator_at(pointer).validate({**non_llm, "tool": "context.build"})
    with pytest.raises(ValidationError):
        _validator_at(pointer).validate({**step, "llmOperation": "other"})


def test_stream_declares_the_last_event_id_header_the_app_accepts() -> None:
    def headers(operation: dict[str, Any]) -> list[tuple[str, bool]]:
        return [
            (parameter["name"].lower(), parameter.get("required", False))
            for parameter in operation.get("parameters", [])
            if parameter["in"] == "header"
        ]

    app_operation = app.openapi()["paths"]["/api/stream"]["get"]
    spec_operation = _spec()["paths"]["/api/stream"]["get"]

    assert headers(spec_operation) == [("last-event-id", False)]
    assert headers(app_operation) == headers(spec_operation)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("status", "completed"),
        ("pullRequest", {"repo": "org/repo"}),
        ("trigger", "cron"),
        ("createdAt", None),
    ],
)
def test_response_validation_rejects_drift(client: TestClient, field: str, value: object) -> None:
    page = client.get("/api/runs?limit=1").json()
    page["items"][0][field] = value

    with pytest.raises(ValidationError):
        _validator_for("get", "/api/runs", "200").validate(page)


@pytest.mark.parametrize("run_changes", RUN_ORIGIN_CASES)
def test_run_origin_validates_against_the_declared_schema(run_changes: dict[str, Any]) -> None:
    listed, detail = run_origin_responses(run_changes)

    _validator_for("get", "/api/runs", "200").validate(listed)
    _validator_for("get", "/api/runs/{run_id}", "200").validate(detail)


@pytest.mark.parametrize("field", ["trigger", "createdAt"])
def test_run_origin_is_required_in_the_list_and_the_detail(client: TestClient, field: str) -> None:
    page = client.get("/api/runs?limit=1").json()
    detail = client.get(RUN_URL).json()
    del page["items"][0][field]
    del detail[field]

    with pytest.raises(ValidationError):
        _validator_for("get", "/api/runs", "200").validate(page)
    with pytest.raises(ValidationError):
        _validator_for("get", "/api/runs/{run_id}", "200").validate(detail)


def test_run_detail_schema_accepts_a_complete_run(client: TestClient) -> None:
    session = client.get(RUN_URL).json()
    detail = {
        **session,
        "pullRequest": {
            **session["pullRequest"],
            "author": "octocat",
            "headRef": "feature",
            "baseRef": "main",
        },
        "findings": [
            {
                "id": "44444444-4444-4444-8444-444444444444",
                "file": "app/service.py",
                "oldLine": None,
                "newLine": 23,
                "endLine": 25,
                "side": "RIGHT",
                "severity": "high",
                "category": "correctness",
                "title": "Contract fixture",
                "body": "The API response must follow the contract.",
                "suggestion": None,
                "confidence": 0.8,
                "ruleName": None,
            }
        ],
        "summary": {"problem": "One bug.", "doneWell": "Clear names.", "effort": "small"},
        "verdict": "blocking",
        "severityCounts": {"critical": 0, "high": 1, "medium": 0, "low": 0, "info": 0},
        "budget": {
            "tokensIn": 1200,
            "tokensOut": 300,
            "costUsd": 0.02,
            "tokenLimit": 60000,
            "costLimitUsd": 0.5,
        },
    }

    _validator_for("get", "/api/runs/{run_id}", "200").validate(detail)


def _resolve(schema: Mapping[str, Any], components: Mapping[str, Any]) -> Mapping[str, Any]:
    while "$ref" in schema:
        schema = components[str(schema["$ref"]).removeprefix("#/components/schemas/")]
    return schema


def _split_null(
    schema: Mapping[str, Any], components: Mapping[str, Any]
) -> tuple[bool, Mapping[str, Any]]:
    """Return whether ``schema`` admits null and the schema of its non-null values."""
    schema = _resolve(schema, components)
    if not TYPED_KEYWORDS & schema.keys():
        return True, {}
    nullable = False
    branches = []
    for branch in schema.get("anyOf") or schema.get("oneOf") or [schema]:
        branch = _resolve(branch, components)
        types = branch.get("type")
        if types == "null":
            nullable = True
            continue
        if isinstance(types, list) and "null" in types:
            nullable = True
            rest = [name for name in types if name != "null"]
            if not rest:
                continue
            branch = {**branch, "type": rest[0] if len(rest) == 1 else rest}
        branches.append(branch)
    if not branches:
        return nullable, {"type": "null"}
    if len(branches) == 1:
        return nullable, branches[0]
    return nullable, {"anyOf": branches}


def _bound(schema: Mapping[str, Any], keyword: str) -> object:
    value = schema.get(keyword)
    return None if value in (ZOD_SAFE_INTEGER, -ZOD_SAFE_INTEGER) else value


def _facets(schema: Mapping[str, Any]) -> dict[str, object]:
    """The value constraints compared field by field; Zod's ``const`` equals a one-item enum."""
    return {
        "type": schema.get("type"),
        "format": schema.get("format"),
        "enum": schema.get("enum", [schema["const"]] if "const" in schema else None),
        **{
            keyword: _bound(schema, keyword)
            for keyword in (
                "minimum",
                "exclusiveMinimum",
                "maximum",
                "exclusiveMaximum",
                "minLength",
                "maxLength",
                "minItems",
                "maxItems",
            )
        },
    }


def _contract_mismatches(
    spec: Mapping[str, Any], zod: Mapping[str, Any], components: Mapping[str, Any], path: str
) -> list[str]:
    """List every difference between a spec schema and its Zod JSON Schema, nested ones too."""
    spec_nullable, spec = _split_null(spec, components)
    zod_nullable, zod = _split_null(zod, components)
    mismatches = []
    if spec_nullable != zod_nullable:
        mismatches.append(f"{path}: nullable {spec_nullable} != {zod_nullable}")
    if "anyOf" in spec or "anyOf" in zod:
        # Fail closed: a union of several non-null schemas has no single shape to compare.
        return [*mismatches, f"{path}: a union of several non-null schemas is not compared"]
    spec_facets, zod_facets = _facets(spec), _facets(zod)
    mismatches += [
        f"{path}: {name} {spec_facets[name]!r} != {zod_facets[name]!r}"
        for name in spec_facets
        if spec_facets[name] != zod_facets[name]
    ]
    if "properties" in spec or "properties" in zod:
        spec_properties = spec.get("properties", {})
        zod_properties = zod.get("properties", {})
        if spec_properties.keys() != zod_properties.keys():
            mismatches.append(
                f"{path}: properties {sorted(spec_properties)} != {sorted(zod_properties)}"
            )
        spec_required = sorted(spec.get("required", []))
        zod_required = sorted(zod.get("required", []))
        if spec_required != zod_required:
            mismatches.append(f"{path}: required {spec_required} != {zod_required}")
        spec_closed = spec.get("additionalProperties") is False
        zod_closed = zod.get("additionalProperties") is False
        if not (spec_closed and zod_closed):
            mismatches.append(
                f"{path}: additionalProperties must be false on both sides: "
                f"spec {spec_closed}, zod {zod_closed}"
            )
        for name in sorted(spec_properties.keys() & zod_properties.keys()):
            mismatches += _contract_mismatches(
                spec_properties[name], zod_properties[name], components, f"{path}.{name}"
            )
    if "items" in spec or "items" in zod:
        mismatches += _contract_mismatches(
            spec.get("items", {}), zod.get("items", {}), components, f"{path}[]"
        )
    return mismatches


# The API already returns these fields (#455, #474). ui main's Zod schema, and therefore the
# honest snapshot at UI_CONTRACT_COMMIT, does not. The mirror compares the rest. When a UI
# commit adds the field, regenerate the snapshot and delete the name here.
_API_FIELDS_BEFORE_UI_SNAPSHOT: dict[str, frozenset[str]] = {
    "Repository": frozenset({"prDescriptionBadge"}),
    "RepositoryUpdate": frozenset({"prDescriptionBadge"}),
    "WorkspaceDailyBudget": frozenset({"id"}),
}


_API_ENUM_VALUES_BEFORE_UI_SNAPSHOT: dict[str, frozenset[str]] = {}


def _spec_shared_with_the_ui_snapshot(component: str, schema: Mapping[str, Any]) -> dict[str, Any]:
    pending = _API_FIELDS_BEFORE_UI_SNAPSHOT.get(component, frozenset())
    pending_enum = _API_ENUM_VALUES_BEFORE_UI_SNAPSHOT.get(component, frozenset())
    copied = copy.deepcopy(dict(schema))
    if pending:
        properties = copied.get("properties")
        if isinstance(properties, dict):
            for name in pending:
                properties.pop(name, None)
        required = copied.get("required")
        if isinstance(required, list):
            copied["required"] = [name for name in required if name not in pending]
    if pending_enum and isinstance(copied.get("enum"), list):
        copied["enum"] = [item for item in copied["enum"] if item not in pending_enum]
    return copied


def test_review_event_approve_is_in_the_ui_snapshot() -> None:
    spec = _components()
    zod = _generated_schemas()
    assert "APPROVE" in spec["ReviewEvent"]["enum"]
    for zod_name in ("repository", "repositoryUpdate"):
        assert "APPROVE" in zod[zod_name]["properties"]["reviewEvent"]["enum"]


@pytest.mark.parametrize("field_name", ("prDescriptionBadge",))
def test_api_fields_before_ui_snapshot_are_not_in_the_ui_snapshot_yet(field_name: str) -> None:
    spec = _components()
    zod = _generated_schemas()
    for component, zod_name in (
        ("Repository", "repository"),
        ("RepositoryUpdate", "repositoryUpdate"),
    ):
        assert field_name in spec[component]["properties"]
        assert field_name not in zod[zod_name]["properties"]


# Exact pre-existing drift between api main and ui@63239332 (outside ui#244):
# - Me.workspaces[].role was added in UI ahead of api#373.
# - policyDiagnostic is optional and omits minimum bounds on integer fields in UI Zod.
_POLICY_DIAGNOSTIC_DRIFT = [
    "{prefix}.policyDiagnostic.actual: minimum 0 != None",
    "{prefix}.policyDiagnostic.column: minimum 1 != None",
    "{prefix}.policyDiagnostic.limit: minimum 0 != None",
    "{prefix}.policyDiagnostic.line: minimum 1 != None",
    "{prefix}.policyDiagnostic.patternIndex: minimum 0 != None",
]
_KNOWN_UI_SNAPSHOT_DRIFT: dict[str, list[str]] = {
    "RunSession": [
        "RunSession: required ['actionCount', 'attempt', 'cancelRequested', 'createdAt', "
        "'engine', 'errorCode', 'finishedAt', 'id', 'model', 'policyDiagnostic', 'provider', "
        "'pullRequest', 'startedAt', 'status', 'summaryOnly', 'trigger', 'triggeredBy', "
        "'usage'] != ['actionCount', 'attempt', 'cancelRequested', 'createdAt', 'engine', "
        "'errorCode', 'finishedAt', 'id', 'model', 'provider', 'pullRequest', 'startedAt', "
        "'status', 'summaryOnly', 'trigger', 'triggeredBy', 'usage']",
        *(entry.format(prefix="RunSession") for entry in _POLICY_DIAGNOSTIC_DRIFT),
    ],
    "RunDetail": [
        "RunDetail: required ['actionCount', 'attempt', 'budget', 'cancelRequested', "
        "'createdAt', 'dataPurged', 'engine', 'errorCode', 'findings', 'finishedAt', 'id', "
        "'model', 'policyDiagnostic', 'provider', 'pullRequest', 'severityCounts', "
        "'startedAt', 'status', 'summary', 'summaryOnly', 'trigger', 'triggeredBy', "
        "'usage', 'verdict'] != ['actionCount', 'attempt', 'budget', 'cancelRequested', "
        "'createdAt', 'dataPurged', 'engine', 'errorCode', 'findings', 'finishedAt', 'id', "
        "'model', 'provider', 'pullRequest', 'severityCounts', 'startedAt', 'status', "
        "'summary', 'summaryOnly', 'trigger', 'triggeredBy', 'usage', 'verdict']",
        *(entry.format(prefix="RunDetail") for entry in _POLICY_DIAGNOSTIC_DRIFT),
    ],
    "RunListPage": [
        "RunListPage.items[]: required ['actionCount', 'attempt', 'cancelRequested', "
        "'createdAt', 'engine', 'errorCode', 'finishedAt', 'id', 'model', "
        "'policyDiagnostic', 'provider', 'pullRequest', 'startedAt', 'status', "
        "'summaryOnly', 'trigger', 'triggeredBy', 'usage'] != ['actionCount', 'attempt', "
        "'cancelRequested', 'createdAt', 'engine', 'errorCode', 'finishedAt', 'id', "
        "'model', 'provider', 'pullRequest', 'startedAt', 'status', 'summaryOnly', "
        "'trigger', 'triggeredBy', 'usage']",
        *(entry.format(prefix="RunListPage.items[]") for entry in _POLICY_DIAGNOSTIC_DRIFT),
    ],
    "Me": [
        "Me.workspaces[]: properties ['id', 'installationId', 'name'] != "
        "['id', 'installationId', 'name', 'role']"
    ],
}


def test_workspace_daily_budget_id_is_not_in_the_ui_snapshot_yet() -> None:
    spec = _components()
    zod = _generated_schemas()
    snapshot_workspace = zod["metricsSummary"]["properties"]["workspaces"]["items"]["properties"]

    assert "id" in spec["WorkspaceDailyBudget"]["properties"]
    assert "id" not in snapshot_workspace


def test_ui_zod_snapshot_covers_the_shared_dtos() -> None:
    assert _generated_schemas().keys() == UI_ZOD_COMPONENTS.keys()
    assert len(UI_ZOD_COMPONENTS) >= 12


def test_contract_mirror_distinguishes_null_only_from_nullable_string() -> None:
    assert _contract_mismatches({"type": "null"}, {"type": "null"}, {}, "cursor") == []
    assert _contract_mismatches({"type": ["null"]}, {"type": "null"}, {}, "cursor") == []
    assert _contract_mismatches({"type": ["string", "null"]}, {"type": "null"}, {}, "cursor")
    assert _contract_mismatches({}, {"type": "null"}, {}, "cursor")
    assert _contract_mismatches({"type": "null"}, {}, {}, "cursor")


@pytest.mark.parametrize(("zod_name", "component"), UI_ZOD_COMPONENTS.items())
def test_component_schemas_mirror_the_ui_zod_contract(zod_name: str, component: str) -> None:
    components = _components()
    shared_components = {
        name: _spec_shared_with_the_ui_snapshot(name, schema) for name, schema in components.items()
    }

    mismatches = _contract_mismatches(
        shared_components[component],
        _generated_schemas()[zod_name],
        shared_components,
        component,
    )

    assert mismatches == _KNOWN_UI_SNAPSHOT_DRIFT.get(component, [])


@pytest.mark.parametrize(
    ("keyword", "kind"),
    [
        ("minimum", "integer"),
        ("exclusiveMinimum", "integer"),
        ("maximum", "integer"),
        ("exclusiveMaximum", "integer"),
        ("minLength", "string"),
        ("maxLength", "string"),
        ("minItems", "array"),
        ("maxItems", "array"),
    ],
)
def test_contract_mirror_compares_every_bound(keyword: str, kind: str) -> None:
    mismatches = _contract_mismatches({"type": kind, keyword: 3}, {"type": kind}, {}, "field")

    assert mismatches == [f"field: {keyword} 3 != None"]


def test_contract_mirror_does_not_pass_unions_it_cannot_compare() -> None:
    spec = {"anyOf": [{"type": "string"}, {"type": "integer"}, {"type": "null"}]}
    zod = {"anyOf": [{"type": "boolean"}, {"type": "object"}, {"type": "null"}]}

    assert _contract_mismatches(spec, zod, {}, "field") == [
        "field: a union of several non-null schemas is not compared"
    ]


@pytest.mark.parametrize(
    ("component", "path", "corrupt"),
    [
        pytest.param(
            "RunDetail",
            "RunDetail.severityCounts",
            lambda schema: schema["properties"].update(
                severityCounts={"anyOf": [schema["properties"]["severityCounts"], {"type": "null"}]}
            ),
            id="nullable-field",
        ),
        pytest.param(
            "ReviewComment",
            "ReviewComment.newLine",
            lambda schema: schema["properties"]["newLine"].update(minimum=0),
            id="lower-bound",
        ),
        pytest.param(
            "RunDetail",
            "RunDetail",
            lambda schema: schema["required"].remove("findings"),
            id="required",
        ),
        pytest.param(
            "Repository",
            "Repository",
            lambda schema: schema["properties"].update(archived={"type": "boolean"}),
            id="extra-field",
        ),
        pytest.param(
            "FileSlice",
            "FileSlice.startLine",
            lambda schema: schema["properties"]["startLine"].update(type="number"),
            id="type",
        ),
        pytest.param(
            "PullRequestRef",
            "RunSession.pullRequest.author",
            lambda schema: schema["properties"]["author"].update(type="string"),
            id="nested-ref",
        ),
        pytest.param(
            "Severity",
            "ReviewComment.severity",
            lambda schema: schema["enum"].reverse(),
            id="enum",
        ),
        pytest.param(
            "RunStatus",
            "RunSession.status",
            lambda schema: schema["enum"].remove("skipped"),
            id="enum-member",
        ),
        pytest.param(
            "Workspace",
            "Me.workspaces[]",
            lambda schema: schema["required"].remove("installationId"),
            id="array-items",
        ),
        pytest.param(
            "Repository",
            "Repository.maxComments",
            lambda schema: schema["properties"]["maxComments"].update(maximum=11),
            id="upper-bound",
        ),
        pytest.param(
            "PullRequestRef",
            "RunSession.pullRequest.number",
            lambda schema: schema["properties"].update(number={"type": "integer", "minimum": 1}),
            id="exclusive-bound",
        ),
        pytest.param(
            "Repository",
            "Repository.fullName",
            lambda schema: schema["properties"]["fullName"].pop("minLength"),
            id="string-bound",
        ),
        pytest.param(
            "RawFileDiff",
            "RawFileDiff",
            lambda schema: schema.update(additionalProperties=True),
            id="additional-properties",
        ),
        pytest.param(
            "Repository",
            "Repository.url",
            lambda schema: schema["properties"]["url"].pop("format"),
            id="format",
        ),
    ],
)
def test_contract_mirror_catches_a_corrupted_spec(
    component: str, path: str, corrupt: Callable[[dict[str, Any]], object]
) -> None:
    components = copy.deepcopy(dict(_components()))
    corrupt(components[component])
    root = path.split(".")[0]
    zod_name = next(name for name, parent in UI_ZOD_COMPONENTS.items() if parent == root)

    mismatches = _contract_mismatches(
        _spec_shared_with_the_ui_snapshot(root, components[root]),
        _generated_schemas()[zod_name],
        components,
        root,
    )

    assert any(mismatch.startswith(f"{path}:") for mismatch in mismatches), mismatches


@pytest.mark.parametrize(("base", "extended"), [("RunSession", "RunDetail"), ("User", "Me")])
def test_flat_extensions_repeat_their_base_schema(base: str, extended: str) -> None:
    base_schema = _components()[base]
    extended_schema = _components()[extended]
    repeated = {name: extended_schema["properties"].get(name) for name in base_schema["properties"]}

    assert repeated == base_schema["properties"]
    assert set(base_schema["required"]) <= set(extended_schema["required"])


def test_enums_match_the_ui_contract_and_the_review_output_model() -> None:
    zod = _generated_schemas()
    components = _components()

    assert components["RunStatus"]["enum"] == zod["runSession"]["properties"]["status"]["enum"]
    assert components["RunTrigger"]["enum"] == zod["runSession"]["properties"]["trigger"]["enum"]
    queue_schema = json.loads((SPEC_PATH.parent / "schemas/review.run.v1.schema.json").read_text())
    queue_run = queue_schema["$defs"]["ReviewRunV1"]
    assert components["RunTrigger"]["enum"] == queue_run["properties"]["trigger"]["enum"]
    assert components["RunTrigger"]["enum"] == list(get_args(RunTrigger.__value__))
    assert components["Severity"]["enum"] == list(get_args(Severity.__value__))
    assert components["Category"]["enum"] == list(get_args(Category.__value__))
    assert components["Severity"]["enum"] == zod["reviewComment"]["properties"]["severity"]["enum"]
    assert components["Category"]["enum"] == zod["reviewComment"]["properties"]["category"]["enum"]
    assert components["RagIndexStatus"]["enum"] == [
        "disabled",
        "empty",
        "building",
        "ready",
        "stale",
        "failed",
    ]


def _python_values(source: object) -> list[object]:
    """The members of an enum, the arguments of a ``Literal`` or its ``type`` alias, a constant."""
    if isinstance(source, type) and issubclass(source, Enum):
        return [member.value for member in source]
    if isinstance(source, TypeAliasType):
        source = source.__value__
    return list(get_args(source)) or [source]


def _schema_values(schema: Mapping[str, Any]) -> list[object]:
    return list(schema["enum"]) if "enum" in schema else [schema["const"]]


def _named_branch(schema: Mapping[str, Any]) -> tuple[bool, dict[str, Any]]:
    """Whether ``schema`` admits null, and its other branch with the ``$ref`` name kept."""
    branches = schema.get("anyOf", [])
    others = [branch for branch in branches if branch != {"type": "null"}]
    if len(branches) == 2 and len(others) == 1:
        return True, others[0]
    notes = {"title", "description"}
    return False, {key: value for key, value in schema.items() if key not in notes}


# Every runtime field whose spec schema is an enum, with each Python type that holds its values.
_RUNTIME_ENUM_FIELDS: list[tuple[str, str, tuple[object, ...]]] = [
    *(
        (dto, field, (source,))
        for dto in ("RunSessionDto", "RunDetailDto")
        for field, source in (("status", RunState), ("engine", Engine), ("trigger", RunTrigger))
    ),
    ("RunDetailDto", "verdict", (Verdict,)),
    ("LatestRunDto", "status", (RunState,)),
    ("LatestRunDto", "verdict", (Verdict,)),
    *(
        (dto, field, sources)
        for dto in ("ReviewCommentDto", "FindingViewDto")
        for field, sources in (
            ("severity", (Severity, FindingSeverity)),
            ("category", (Category, FindingCategory)),
        )
    ),
    ("FindingViewDto", "side", (Side, FindingSide, DiffSide)),
    ("ReviewSummaryDto", "effort", (Effort,)),
    ("MetricsSummaryDto", "range", (MetricsRange,)),
    *(
        (f"{kind}RulesStatusDto", "path", (RulesDocumentPath, RULES_DOCUMENT_PATH))
        for kind in ("Present", "Missing", "Invalid", "Unavailable", "Pending")
    ),
    *(
        (dto, field, sources)
        for dto in ("RepositoryDto", "RepositoryUpdateDto")
        for field, sources in (
            ("defaultEngine", (RepositoryEngine,)),
            ("waitForCi", (WaitForCi, StoredWaitForCi)),
            ("reviewEvent", (ReviewEvent,)),
            (
                "severityThreshold",
                (SeverityThreshold, StoredSeverityThreshold, SeverityThresholdValue),
            ),
        )
    ),
]


@pytest.mark.parametrize(
    ("dto", "field", "sources"),
    _RUNTIME_ENUM_FIELDS,
    ids=[f"{dto}.{field}" for dto, field, _ in _RUNTIME_ENUM_FIELDS],
)
def test_runtime_run_dtos_declare_the_enums_of_the_spec(
    dto: str, field: str, sources: tuple[object, ...]
) -> None:
    response = TestClient(app).get("/openapi.json")
    assert response.status_code == 200
    runtime = response.json()["components"]["schemas"]
    runtime_field = runtime[dto]["properties"][field]
    spec_field = _components()[dto.removesuffix("Dto")]["properties"][field]

    runtime_nullable, runtime_shape = _named_branch(runtime_field)
    spec_nullable, spec_shape = _named_branch(spec_field)
    # The shape of the spec: a ``$ref`` to the named enum, or an inline enum or const.
    assert runtime_shape == spec_shape
    # An optional field is a PATCH field: omitted keeps the value, and the DTO rejects an
    # explicit null itself, so the null branch the schema gives it says nothing about the value.
    if field in runtime[dto].get("required", []):
        assert runtime_nullable == spec_nullable
    values = _schema_values(_split_null(runtime_field, runtime)[1])
    assert values == _schema_values(_split_null(spec_field, _components())[1])
    for source in sources:
        assert _python_values(source) == values, source


@pytest.mark.parametrize(
    "name",
    ["PullRequestDto", "PullRequestDetailDto", "RunSessionDto", "RunDetailDto"],
)
def test_runtime_provider_is_required_without_a_github_default(name: str) -> None:
    schema = app.openapi()["components"]["schemas"][name]
    assert "provider" in schema["required"]
    assert "default" not in schema["properties"]["provider"]


def test_runs_repo_filter_bounds_match_the_repository_name_constant() -> None:
    parameters = _spec()["paths"]["/api/runs"]["get"]["parameters"]
    (repo,) = [parameter for parameter in parameters if parameter.get("name") == "repo"]

    assert repo["in"] == "query"
    assert (repo["schema"]["minLength"], repo["schema"]["maxLength"]) == (
        1,
        REPOSITORY_FULL_NAME_MAX_LENGTH,
    )


def test_repository_update_validates_and_returns_the_repository_schema(client: TestClient) -> None:
    url = f"/api/repos/{REPOSITORY_ID}"
    updated = client.patch(url, json={"waitForCi": "never", "maxComments": 3})
    review_event = client.patch(url, json={"reviewEvent": "REQUEST_CHANGES"})
    approve_event = client.patch(url, json={"reviewEvent": "APPROVE"})
    invalid = [
        client.patch(url, json=body)
        for body in (
            {"maxComments": 0},
            {"maxComments": 11},
            {"waitForCi": "sometimes"},
            {"reviewEvent": "MERGE"},
            {"name": "renamed"},
            {"enabled": None},
            {},
            # deep (SandboxEngine) is phase 3: the API accepts only fast.
            {"defaultEngine": "deep"},
        )
    ]
    missing = client.patch(f"/api/repos/{UNKNOWN_RUN_ID}", json={"enabled": False})

    assert updated.status_code == 200
    assert (updated.json()["waitForCi"], updated.json()["maxComments"]) == ("never", 3)
    assert review_event.json()["reviewEvent"] == "REQUEST_CHANGES"
    assert approve_event.status_code == 200
    assert approve_event.json()["reviewEvent"] == "APPROVE"
    _validator_for("patch", "/api/repos/{repo_id}", "200").validate(updated.json())
    _validator_for("patch", "/api/repos/{repo_id}", "200").validate(approve_event.json())
    assert [response.status_code for response in invalid] == [422] * 8
    assert missing.status_code == 404


def test_repository_review_settings_round_trip_and_clear(client: TestClient) -> None:
    url = f"/api/repos/{REPOSITORY_ID}"
    defaults = client.get(url).json()
    patched = client.patch(
        url, json={"branchFilter": ["main", "release/**"], "severityThreshold": "critical"}
    )
    stored = client.get(url).json()
    twenty = client.patch(url, json={"branchFilter": [f"release/{n}" for n in range(20)]})
    cleared = client.patch(url, json={"branchFilter": []})

    assert (
        defaults["branchFilter"],
        defaults["severityThreshold"],
        defaults["installationAvailable"],
    ) == ([], "all", True)
    assert patched.status_code == 200
    _validator_for("patch", "/api/repos/{repo_id}", "200").validate(patched.json())
    assert (stored["branchFilter"], stored["severityThreshold"]) == (
        ["main", "release/**"],
        "critical",
    )
    assert twenty.status_code == 200 and len(twenty.json()["branchFilter"]) == 20
    assert cleared.status_code == 200
    assert (cleared.json()["branchFilter"], cleared.json()["severityThreshold"]) == ([], "critical")


def test_repository_rag_toggle_round_trip(client: TestClient) -> None:
    url = f"/api/repos/{REPOSITORY_ID}"
    disabled = {
        "status": "disabled",
        "indexedCommitSha": None,
        "indexedAt": None,
        "fileCount": 0,
        "symbolCount": 0,
        "lastErrorCode": None,
    }
    defaults = client.get(url).json()
    listed = client.get("/api/repos").json()
    enabled = client.patch(url, json={"ragEnabled": True})
    stored = client.get(url).json()
    disabled_again = client.patch(url, json={"ragEnabled": False})

    assert (defaults["ragEnabled"], defaults["ragIndex"]) == (False, disabled)
    assert (listed[0]["ragEnabled"], listed[0]["ragIndex"]) == (False, disabled)
    assert enabled.status_code == 200
    _validator_for("patch", "/api/repos/{repo_id}", "200").validate(enabled.json())
    assert (enabled.json()["ragEnabled"], enabled.json()["ragIndex"]) == (
        True,
        {**disabled, "status": "empty"},
    )
    assert (stored["ragEnabled"], stored["ragIndex"]["status"]) == (True, "empty")
    assert disabled_again.status_code == 200
    assert (disabled_again.json()["ragEnabled"], disabled_again.json()["ragIndex"]) == (
        False,
        disabled,
    )


def test_published_rag_index_validates_against_the_spec_and_the_ui_zod_schema(
    client: TestClient,
) -> None:
    repositories = ContractRepositories()
    repositories.item = replace(
        REPOSITORY,
        rag_enabled=True,
        rag_index=RagIndex(
            RagIndexStatus.STALE,
            "a" * 40,
            # The same instant as a database session outside UTC returns it.
            datetime(2026, 10, 16, 11, 30, tzinfo=timezone(timedelta(hours=2))),
            12,
            340,
            "github_rate_limited",
        ),
    )
    app.dependency_overrides[get_repository_settings] = lambda: lambda: repositories

    response = client.get(f"/api/repos/{REPOSITORY_ID}")

    assert response.status_code == 200
    assert response.json()["ragIndex"] == {
        "status": "stale",
        "indexedCommitSha": "a" * 40,
        "indexedAt": "2026-10-16T09:30:00Z",
        "fileCount": 12,
        "symbolCount": 340,
        "lastErrorCode": "github_rate_limited",
    }
    body = response.json()
    _validator_for("get", "/api/repos/{repo_id}", "200").validate(body)
    # The UI snapshot does not know prDescriptionBadge yet.
    assert isinstance(body["prDescriptionBadge"], bool)
    assert body["skipTitleKeywords"] == []
    ui_body = {key: value for key, value in body.items() if key != "prDescriptionBadge"}
    Draft202012Validator(_generated_schemas()["repository"]).validate(ui_body)


@pytest.mark.parametrize(
    ("name", "body"), INVALID_REVIEW_SETTINGS.items(), ids=INVALID_REVIEW_SETTINGS.keys()
)
def test_repository_update_rejects_invalid_review_settings(
    client: TestClient, name: str, body: dict[str, object]
) -> None:
    url = f"/api/repos/{REPOSITORY_ID}"

    # Escaped JSON text: httpx's ``json=`` cannot UTF-8-encode a lone surrogate (#149).
    rejected = client.patch(
        url, content=json.dumps(body), headers={"Content-Type": "application/json"}
    )
    stored = client.get(url).json()

    assert rejected.status_code == 422
    if name == "branch-filter-lone-surrogate":
        # The ASCII-escaped fallback body keeps FastAPI's default shape (app/main.py).
        (detail,) = rejected.json()["detail"]
        assert detail["loc"] == ["body", "branchFilter"]
        assert detail["msg"] != "Invalid input"
        assert detail["input"] == body["branchFilter"]
    assert (stored["branchFilter"], stored["severityThreshold"]) == ([], "all")
    assert (stored["ragEnabled"], stored["ragIndex"]["status"]) == (False, "disabled")


def test_pulls_page_derives_the_latest_run_verdict(client: TestClient) -> None:
    page = client.get(f"/api/repos/{REPOSITORY_ID}/pulls").json()

    assert [item["latestRun"] for item in page["items"]] == [
        {"id": str(RUN_ID), "status": "succeeded", "verdict": "blocking"},
        None,
    ]
    assert page["nextCursor"] is None
    assert client.get(f"/api/repos/{REPOSITORY_ID}/pulls?state=merged").status_code == 422
    assert client.get(f"/api/repos/{REPOSITORY_ID}/pulls?cursor=bad").status_code == 422


def test_browser_contract_documents_auth_configuration_and_provider_failures() -> None:
    paths = _spec()["paths"]
    for path, item in paths.items():
        if path.startswith("/api/"):
            for method, operation in item.items():
                # Static public reads need no auth configuration.
                if method in HTTP_METHODS and path not in {
                    "/api/badges/github/{owner}/{repo}.svg",
                    "/api/badges/github/{owner}/{repo}/pulls/{number}.svg",
                    "/api/agent/instructions",
                }:
                    assert "503" in operation["responses"], (method, path)
    assert "502" in paths["/api/auth/github/callback"]["post"]["responses"]


def test_changed_rerun_origin_uses_existing_conflict_wire_contract(client: TestClient) -> None:
    response = client.post(f"/api/runs/{ORIGIN_CHANGED_RUN_ID}/rerun")
    assert response.status_code == 409
    assert response.json() == {
        "detail": "the pull request has an active run or is closed, "
        "or repository reviews are paused or unavailable"
    }
    _validator_for("post", "/api/runs/{run_id}/rerun", "409").validate(response.json())
