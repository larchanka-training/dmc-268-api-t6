"""Rules playground simulations (#311 Part 1): input checks, use cases and the HTTP surface."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.bootstrap.reviews_api import get_create_rules_simulation, get_rules_simulation
from app.main import app
from app.modules.reviews.application.llm import RunCallContext
from app.modules.reviews.application.rules_simulation import (
    ActiveRulesSimulationExists,
    CreateRulesSimulation,
    GetRulesSimulation,
    RulesSimulation,
    RulesSimulationBudgetPaused,
    RulesSimulationMode,
    RulesSimulationRejected,
    RulesSimulationRequest,
    RulesSimulationStatus,
    SimulationFinding,
    SimulationRequirement,
    SimulationStopReason,
    SimulationUsage,
    check_simulation_input,
    simulation_call_context,
)
from app.modules.reviews.infrastructure.rules_simulation_store import (
    SqlAlchemyRulesSimulationUnitOfWork,
)
from tests.openapi_contract import _components, _validator_for
from tests.portal_test_client import authenticated_test_client
from tests.rules_simulation_fakes import (
    STORED_CONTEXT,
    VISIBLE_REPOSITORY_ID,
    FakeRulesSimulations,
)

REPOSITORY_ID = VISIBLE_REPOSITORY_ID
SECRET = "sk-sandbox-SECRET-4f1c"
CREATED_AT = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
FIRST_ID = UUID(int=1)
SECOND_ID = UUID(int=2)
DIFF = "@@ -1,2 +1,2 @@\n import os\n-a = 1\n+a = 2\n"


def _request(
    *,
    mode: RulesSimulationMode = RulesSimulationMode.CODE,
    path: str = "src/app.py",
    content: str = "print('hello')\n",
    rules_md: str = "",
) -> RulesSimulationRequest:
    return RulesSimulationRequest(
        repository_id=REPOSITORY_ID, mode=mode, path=path, content=content, rules_md=rules_md
    )


def _rejection(request: RulesSimulationRequest) -> RulesSimulationRejected:
    with pytest.raises(RulesSimulationRejected) as caught:
        check_simulation_input(request)
    return caught.value


@pytest.mark.parametrize(
    "rules_md",
    [
        "",
        "# Rules\n\nPrefer explicit errors.\n",
        "```review-ignore\ngenerated/**\n```\n",
    ],
    ids=["defaults-only", "prose", "ignore-block"],
)
@pytest.mark.parametrize("mode", list(RulesSimulationMode))
def test_a_valid_input_passes(mode: RulesSimulationMode, rules_md: str) -> None:
    content = DIFF if mode is RulesSimulationMode.DIFF else "print('hello')\n"

    check_simulation_input(_request(mode=mode, content=content, rules_md=rules_md))


@pytest.mark.parametrize(
    "content",
    [
        "diff --git a/src/app.py b/src/app.py\nindex 1..2 100644\n--- a/src/app.py\n"
        "+++ b/src/app.py\n" + DIFF,
        DIFF.replace("\n", "\r\n"),
        "@@ -1,3 +1,3 @@\n a\n\n-b\n+c\n",
        DIFF + "\n\n",
        "@@ -1,3 +1,3 @@\r\n a\r\n\r\n-b\r\n+c",
        "@@ -1 +1 @@\r\n-a\r\n\\ No newline at end of file\r\n+b",
    ],
    ids=[
        "git-headers",
        "crlf",
        "blank-context-line-without-its-space",
        "blank-tail",
        "crlf-without-a-final-newline",
        "crlf-with-the-no-newline-marker",
    ],
)
def test_a_pasted_diff_of_one_file_passes(content: str) -> None:
    check_simulation_input(_request(mode=RulesSimulationMode.DIFF, content=content))


@pytest.mark.parametrize(
    "content",
    [
        "print('hello')\n",
        "@@ -1 +1 @@\n-a\n",
        "@@ -1 +1 @@\n-a\n+b\n+c\n",
        "@@ -0,0 +0 @@\n+b\n",
        "@@ -0,0 +0,0 @@\n",
        "@@ -1 +1 @@\n a\n",
        "@@ -5 +5 @@\n-a\n+b\n@@ -1 +1 @@\n-a\n+b\n",
        DIFF + "diff --git a/src/b.py b/src/b.py\n" + DIFF,
        f"@@ -{'9' * 5_000} +1 @@\n-a\n+b\n",
        f"@@ -1 +1,{'9' * 11} @@\n-a\n+b\n",
    ],
    ids=[
        "no-hunk",
        "cut",
        "extra-line",
        "line-zero",
        "no-lines",
        "no-changed-line",
        "hunks-out-of-order",
        "two-files",
        "number-python-cannot-convert",
        "number-past-any-file",
    ],
)
def test_a_pasted_diff_that_cannot_be_read_is_rejected(content: str) -> None:
    rejection = _rejection(_request(mode=RulesSimulationMode.DIFF, content=content))

    assert rejection.code == "content_invalid"


@pytest.mark.parametrize(
    "path",
    ["", "/src/app.py", "src//app.py", "src/../app.py", "src\\app.py", "src/a\x00.py", "\ud800"],
    ids=["empty", "absolute", "empty-segment", "dot-dot", "backslash", "nul", "lone-surrogate"],
)
def test_a_path_that_is_not_a_canonical_repository_path_is_rejected(path: str) -> None:
    rejection = _rejection(_request(path=path))

    assert rejection.code == "path_invalid"


@pytest.mark.parametrize("content", ["a\x00b", "x\ud800y"], ids=["nul", "lone-surrogate"])
def test_content_that_is_not_storable_utf8_text_is_rejected(content: str) -> None:
    rejection = _rejection(_request(content=content))

    assert rejection.code == "content_invalid"


def test_content_over_64_kib_of_utf8_is_rejected_with_the_limit() -> None:
    at_limit = "é" * 32_768  # 65 536 UTF-8 bytes

    check_simulation_input(_request(content=at_limit))
    rejection = _rejection(_request(content=at_limit + "a"))

    assert rejection.code == "content_too_large"
    assert (rejection.limit, rejection.actual) == (65_536, 65_537)


@pytest.mark.parametrize(
    ("rules_md", "code", "line", "column", "limit", "actual"),
    [
        ("a" * 65_537, "policy_document_too_large", None, None, 65_536, 65_537),
        ("ok\nb\x01", "policy_document_control_character", 2, 2, None, None),
        ("rules \ud800", "policy_document_decode_error", None, None, None, None),
        ("```review-ignore\nsrc/**\n", "policy_ignore_block_unclosed", 1, None, None, None),
        ("```review-ignore\nsrc/[ab]\n```\n", "policy_ignore_pattern_invalid", 2, 5, None, None),
        ("a" * 40_000, "policy_prompt_budget_exceeded", None, None, 12_000, None),
    ],
    ids=["too-large", "control-character", "lone-surrogate", "unclosed", "bad-mask", "tokens"],
)
def test_rules_outside_the_format_or_its_limits_are_rejected_with_a_diagnostic(
    rules_md: str,
    code: str,
    line: int | None,
    column: int | None,
    limit: int | None,
    actual: int | None,
) -> None:
    rejection = _rejection(_request(rules_md=rules_md))

    assert rejection.code == "rules_invalid"
    [diagnostic] = rejection.diagnostics
    assert (diagnostic.code, diagnostic.line, diagnostic.column) == (code, line, column)
    assert diagnostic.retryable is False
    assert diagnostic.limit == limit
    if actual is not None:
        assert diagnostic.actual == actual
    if code == "policy_prompt_budget_exceeded":
        assert diagnostic.actual is not None and diagnostic.actual > 12_000


def test_a_rules_diagnostic_never_quotes_the_rules() -> None:
    rejection = _rejection(_request(rules_md=f"```review-ignore\n{SECRET}/[x]\n```\n"))

    [diagnostic] = rejection.diagnostics
    assert diagnostic.code == "policy_ignore_pattern_invalid"
    assert SECRET not in diagnostic.message
    assert SECRET not in str(rejection)


class Clock:
    def __init__(self) -> None:
        self.now = CREATED_AT

    def __call__(self) -> datetime:
        return self.now


class Ids:
    def __init__(self) -> None:
        self._ids = iter((FIRST_ID, SECOND_ID, UUID(int=3)))

    def __call__(self) -> UUID:
        return next(self._ids)


def _use_cases(
    store: FakeRulesSimulations, clock: Clock
) -> tuple[CreateRulesSimulation, GetRulesSimulation]:
    return (
        CreateRulesSimulation(lambda: store, now=clock, new_id=Ids()),
        GetRulesSimulation(lambda: store, now=clock),
    )


def test_a_created_simulation_is_queued_and_read_back() -> None:
    store, clock = FakeRulesSimulations(), Clock()
    create, get = _use_cases(store, clock)

    created = asyncio.run(create.execute(_request(mode=RulesSimulationMode.DIFF, content=DIFF)))
    read = asyncio.run(get.execute(FIRST_ID))

    expected = RulesSimulation(
        id=FIRST_ID,
        repository_id=REPOSITORY_ID,
        mode=RulesSimulationMode.DIFF,
        path="src/app.py",
        status=RulesSimulationStatus.QUEUED,
        error_code=None,
        created_at=CREATED_AT,
        finished_at=None,
    )
    assert created == expected
    assert read == expected


class RecordingQueue:
    """The publisher of the API process; it must be called after the commit."""

    def __init__(self, store: FakeRulesSimulations, error: Exception | None = None) -> None:
        self._store = store
        self._error = error
        self.published: list[UUID] = []

    async def publish_simulation(self, simulation_id: UUID) -> None:
        assert not self._store.in_transaction, "a broker call inside a database transaction"
        assert simulation_id in self._store.rows, "a worker would not find the simulation"
        self.published.append(simulation_id)
        if self._error is not None:
            raise self._error


def test_a_created_simulation_is_sent_to_the_worker_once_it_is_stored() -> None:
    store, clock = FakeRulesSimulations(), Clock()
    queue = RecordingQueue(store)
    create = CreateRulesSimulation(lambda: store, queue, now=clock, new_id=Ids())

    created = asyncio.run(create.execute(_request()))
    with pytest.raises(ActiveRulesSimulationExists):
        asyncio.run(create.execute(_request()))

    assert created is not None and created.status is RulesSimulationStatus.QUEUED
    assert queue.published == [FIRST_ID]


def test_a_simulation_the_broker_refused_fails_and_frees_its_user(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store, clock = FakeRulesSimulations(), Clock()
    queue = RecordingQueue(store, ConnectionError("broker is down"))
    create = CreateRulesSimulation(lambda: store, queue, now=clock, new_id=Ids())
    get = GetRulesSimulation(lambda: store, now=clock)

    first = asyncio.run(create.execute(_request()))
    read = asyncio.run(get.execute(FIRST_ID))
    second = asyncio.run(create.execute(_request()))

    # The answer of the POST stays the accepted one; the page reads the failure with GET.
    assert first is not None and first.status is RulesSimulationStatus.QUEUED
    assert read is not None
    assert (read.status, read.error_code) == (RulesSimulationStatus.FAILED, "internal_error")
    assert second is not None and second.id == SECOND_ID
    assert str(FIRST_ID) in caplog.text


def test_a_simulation_a_worker_took_is_not_failed_by_a_lost_confirm() -> None:
    """The broker may deliver a message whose confirm the API never got."""
    store, clock = FakeRulesSimulations(), Clock()

    class LostConfirm(RecordingQueue):
        async def publish_simulation(self, simulation_id: UUID) -> None:
            _finish(store, status=RulesSimulationStatus.RUNNING)
            raise TimeoutError

    create = CreateRulesSimulation(lambda: store, LostConfirm(store), now=clock, new_id=Ids())
    asyncio.run(create.execute(_request()))

    assert store.rows[FIRST_ID][1].status is RulesSimulationStatus.RUNNING


def test_a_repository_the_caller_cannot_see_creates_nothing() -> None:
    store, clock = FakeRulesSimulations(visible=frozenset()), Clock()
    create, _ = _use_cases(store, clock)

    assert asyncio.run(create.execute(_request())) is None
    assert store.rows == {}


class _RevokedAfterTheCheck(FakeRulesSimulations):
    """The caller loses the repository right after it was found visible."""

    async def repository_visible(self, repository_id: UUID) -> bool:
        seen = await super().repository_visible(repository_id)
        self.visible = frozenset()
        return seen


def test_a_repository_revoked_before_the_budget_is_read_creates_nothing() -> None:
    store, clock = _RevokedAfterTheCheck(), Clock()
    create, _ = _use_cases(store, clock)

    assert asyncio.run(create.execute(_request())) is None
    assert store.rows == {}


def test_a_refused_input_never_opens_a_transaction() -> None:
    store, clock = FakeRulesSimulations(), Clock()
    create, _ = _use_cases(store, clock)

    with pytest.raises(RulesSimulationRejected):
        asyncio.run(create.execute(_request(path="")))
    assert store.entered == 0


def test_a_second_simulation_while_one_is_active_names_the_active_one() -> None:
    store, clock = FakeRulesSimulations(), Clock()
    create, _ = _use_cases(store, clock)
    asyncio.run(create.execute(_request()))

    with pytest.raises(ActiveRulesSimulationExists) as caught:
        asyncio.run(create.execute(_request()))

    assert caught.value.simulation_id == FIRST_ID
    assert set(store.rows) == {FIRST_ID}


@pytest.mark.parametrize(
    ("daily", "spent", "accepted"),
    [("1", "0.50", True), ("1", "0.51", False), ("0", "100", True)],
    ids=["half-a-dollar-left", "less-left", "no-daily-limit"],
)
def test_a_simulation_needs_the_fast_run_limit_left_in_the_daily_budget(
    daily: str, spent: str, accepted: bool
) -> None:
    store, clock = FakeRulesSimulations(), Clock()
    store.budget = (Decimal(daily), Decimal(spent))
    create, _ = _use_cases(store, clock)

    if accepted:
        assert asyncio.run(create.execute(_request())) is not None
    else:
        with pytest.raises(RulesSimulationBudgetPaused, match="^budget_paused$"):
            asyncio.run(create.execute(_request()))

    assert len(store.rows) == (1 if accepted else 0)


def test_an_active_simulation_is_named_before_the_budget_is_checked() -> None:
    """The page follows the ``id``; the simulation itself may have spent the budget."""
    store, clock = FakeRulesSimulations(), Clock()
    create, _ = _use_cases(store, clock)
    asyncio.run(create.execute(_request()))
    store.budget = (Decimal("1"), Decimal("1"))

    with pytest.raises(ActiveRulesSimulationExists) as caught:
        asyncio.run(create.execute(_request()))

    assert caught.value.simulation_id == FIRST_ID


@pytest.mark.parametrize(
    ("elapsed", "status", "error_code"),
    [
        (timedelta(seconds=599), RulesSimulationStatus.QUEUED, None),
        (timedelta(minutes=10), RulesSimulationStatus.FAILED, "deadline_exceeded"),
    ],
    ids=["before-the-deadline", "at-the-deadline"],
)
def test_a_simulation_not_finished_within_10_minutes_reads_as_failed(
    elapsed: timedelta, status: RulesSimulationStatus, error_code: str | None
) -> None:
    store, clock = FakeRulesSimulations(), Clock()
    create, get = _use_cases(store, clock)
    asyncio.run(create.execute(_request()))
    clock.now = CREATED_AT + elapsed

    read = asyncio.run(get.execute(FIRST_ID))

    assert read is not None
    assert (read.status, read.error_code) == (status, error_code)
    assert read.finished_at == (None if error_code is None else clock.now)
    assert store.rows[FIRST_ID][1] == read


@pytest.mark.parametrize("read_first", [True, False], ids=["after-a-read", "without-a-read"])
def test_an_overdue_simulation_no_longer_blocks_a_new_one(read_first: bool) -> None:
    store, clock = FakeRulesSimulations(), Clock()
    create, get = _use_cases(store, clock)
    asyncio.run(create.execute(_request()))
    clock.now = CREATED_AT + timedelta(minutes=10)
    if read_first:
        asyncio.run(get.execute(FIRST_ID))

    created = asyncio.run(create.execute(_request()))

    assert created is not None
    assert (created.id, created.status) == (SECOND_ID, RulesSimulationStatus.QUEUED)
    assert store.rows[FIRST_ID][1].error_code == "deadline_exceeded"


def test_another_users_or_an_unknown_simulation_is_not_found() -> None:
    store, clock = FakeRulesSimulations(), Clock()
    create, _ = _use_cases(store, clock)
    asyncio.run(create.execute(_request()))
    _, other_get = _use_cases(store.for_user(43), clock)
    _, get = _use_cases(store, clock)

    assert asyncio.run(other_get.execute(FIRST_ID)) is None
    assert asyncio.run(get.execute(UUID(int=99))) is None


def test_a_simulation_calls_the_gateway_as_one_fast_attempt_until_its_deadline() -> None:
    simulation = RulesSimulation(
        id=UUID(int=1),
        repository_id=VISIBLE_REPOSITORY_ID,
        mode=RulesSimulationMode.CODE,
        path="src/app.py",
        status=RulesSimulationStatus.RUNNING,
        error_code=None,
        created_at=datetime(2026, 12, 15, 12, 0, tzinfo=UTC),
        finished_at=None,
    )

    assert simulation_call_context(simulation, UUID(int=2)) == RunCallContext(
        run_id=UUID(int=1),
        workspace_id=UUID(int=2),
        attempt=1,
        engine="fast",
        deadline=datetime(2026, 12, 15, 12, 10, tzinfo=UTC),
    )


def test_the_store_refuses_to_work_without_a_scope() -> None:
    with pytest.raises(ValueError, match="AuthScope"):
        SqlAlchemyRulesSimulationUnitOfWork(async_sessionmaker(), None)


SIMULATIONS = f"/api/repos/{REPOSITORY_ID}/rules-simulations"
POST_SPEC = "/api/repos/{repo_id}/rules-simulations"
GET_SPEC = "/api/rules-simulations/{simulation_id}"
VALID_BODY = {"mode": "code", "path": "src/app.py", "content": "print(1)\n", "rulesMd": ""}


@pytest.fixture
def store() -> FakeRulesSimulations:
    return FakeRulesSimulations()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def client(store: FakeRulesSimulations, clock: Clock) -> Iterator[TestClient]:
    create, get = _use_cases(store, clock)
    app.dependency_overrides[get_create_rules_simulation] = lambda: create
    app.dependency_overrides[get_rules_simulation] = lambda: get
    try:
        yield authenticated_test_client(app)
    finally:
        app.dependency_overrides.clear()


def test_a_simulation_is_accepted_with_202_and_read_by_id(client: TestClient) -> None:
    created = client.post(SIMULATIONS, json=VALID_BODY)
    read = client.get(f"/api/rules-simulations/{FIRST_ID}")

    assert created.status_code == 202
    expected = {
        "id": str(FIRST_ID),
        "repositoryId": str(REPOSITORY_ID),
        "mode": "code",
        "path": "src/app.py",
        "status": "queued",
        "errorCode": None,
        "createdAt": "2026-11-10T12:00:00Z",
        "finishedAt": None,
        "findings": None,
        "stopReason": None,
        "context": None,
        "tokensIn": 0,
        "tokensOut": 0,
        "costUsd": 0.0,
    }
    assert created.json() == expected
    _validator_for("post", POST_SPEC, "202").validate(created.json())
    assert (read.status_code, read.json()) == (200, expected)
    _validator_for("get", GET_SPEC, "200").validate(read.json())


def _finish(store: FakeRulesSimulations, **changes: Any) -> None:
    """The stored simulation as the worker leaves it."""
    owner, simulation = store.rows[FIRST_ID]
    store.rows[FIRST_ID] = (owner, dataclasses.replace(simulation, **changes))


_RULE_FINDING = SimulationFinding(
    path="src/app.py",
    line=7,
    start_line=5,
    severity="high",
    category="security",
    title="Prints a secret",
    body="The key is printed.",
    suggestion="pass",
    confidence=0.9,
    rule_name=".review/rules.md",
    verification="supported",
    requirement_refs=(
        SimulationRequirement(1, 2, check_id=None),
        SimulationRequirement(4, 4, check_id="E1"),
    ),
)


_RULE_FINDING_JSON: dict[str, Any] = {
    "path": "src/app.py",
    "line": 7,
    "startLine": 5,
    "severity": "high",
    "category": "security",
    "title": "Prints a secret",
    "body": "The key is printed.",
    "suggestion": "pass",
    "confidence": 0.9,
    "ruleName": ".review/rules.md",
    "verification": "supported",
    "requirementRefs": [
        {"startLine": 1, "endLine": 2, "checkId": None},
        {"startLine": 4, "endLine": 4, "checkId": "E1"},
    ],
}
_NULLABLE = ("startLine", "suggestion", "ruleName", "verification", "requirementRefs")
_CONTEXT_JSON = {
    "path": "src/app.py",
    "language": "Python",
    "tokens": 1240,
    "symbols": ["load_total"],
    "imports": ["sqlite3", "app.db"],
    "rules": [
        {"source": ".review/rules.md", "checksum": "a" * 64},
        {"source": "service-defaults", "checksum": "b" * 64},
    ],
}


def test_a_succeeded_simulation_reads_with_its_findings_tokens_and_cost(
    client: TestClient, store: FakeRulesSimulations
) -> None:
    client.post(SIMULATIONS, json=VALID_BODY)
    # As a finding is read that was stored without a verdict.
    bare = dataclasses.replace(
        _RULE_FINDING,
        line=9,
        start_line=None,
        suggestion=None,
        rule_name=None,
        verification=None,
        requirement_refs=None,
    )
    _finish(
        store,
        status=RulesSimulationStatus.SUCCEEDED,
        finished_at=CREATED_AT + timedelta(minutes=1),
        findings=(_RULE_FINDING, bare),
        context=STORED_CONTEXT,
        usage=SimulationUsage(tokens_in=1200, tokens_out=90, cost_usd=Decimal("0.012345")),
    )

    read = client.get(f"/api/rules-simulations/{FIRST_ID}")

    assert read.status_code == 200
    _validator_for("get", GET_SPEC, "200").validate(read.json())
    # The page of the playground (ui#187) needs numbers, and the keys of null values too.
    assert read.json() == {
        "id": str(FIRST_ID),
        "repositoryId": str(REPOSITORY_ID),
        "mode": "code",
        "path": "src/app.py",
        "status": "succeeded",
        "errorCode": None,
        "createdAt": "2026-11-10T12:00:00Z",
        "finishedAt": "2026-11-10T12:01:00Z",
        "findings": [
            _RULE_FINDING_JSON,
            {**_RULE_FINDING_JSON, "line": 9, **dict.fromkeys(_NULLABLE)},
        ],
        "stopReason": None,
        "context": _CONTEXT_JSON,
        "tokensIn": 1200,
        "tokensOut": 90,
        "costUsd": 0.012345,
    }


@pytest.mark.parametrize(
    "schema", ["", "Finding", "Requirement", "Context", "Rules"], ids=lambda name: name or "itself"
)
def test_the_contract_promises_every_key_of_a_simulation(schema: str) -> None:
    contract = _components()[f"RulesSimulation{schema}"]

    assert set(contract["required"]) == set(contract["properties"])


@pytest.mark.parametrize("reason", ["all_changes_ignored", "diff_too_large"])
def test_a_simulation_that_asked_no_model_says_why(
    client: TestClient, store: FakeRulesSimulations, reason: SimulationStopReason
) -> None:
    client.post(SIMULATIONS, json=VALID_BODY)
    _finish(
        store,
        status=RulesSimulationStatus.SUCCEEDED,
        finished_at=CREATED_AT,
        findings=(),
        stop_reason=reason,
    )

    read = client.get(f"/api/rules-simulations/{FIRST_ID}")

    _validator_for("get", GET_SPEC, "200").validate(read.json())
    assert (read.json()["findings"], read.json()["stopReason"]) == ([], reason)


@pytest.mark.parametrize("cost", ["0", "0.02"], ids=["no-call-made", "paid-before-the-failure"])
def test_a_simulation_failed_by_its_deadline_reads_with_what_it_cost(
    client: TestClient, store: FakeRulesSimulations, clock: Clock, cost: str
) -> None:
    client.post(SIMULATIONS, json=VALID_BODY)
    _finish(store, usage=SimulationUsage(tokens_in=5, tokens_out=1, cost_usd=Decimal(cost)))
    clock.now += timedelta(minutes=10)

    body = client.get(f"/api/rules-simulations/{FIRST_ID}").json()

    _validator_for("get", GET_SPEC, "200").validate(body)
    assert (body["status"], body["errorCode"], body["findings"], body["costUsd"]) == (
        "failed",
        "deadline_exceeded",
        None,
        float(cost),
    )


def test_an_unseen_repository_or_simulation_is_404(client: TestClient) -> None:
    repository = client.post(f"/api/repos/{UUID(int=5)}/rules-simulations", json=VALID_BODY)
    simulation = client.get(f"/api/rules-simulations/{UUID(int=5)}")

    assert (repository.status_code, repository.json()) == (404, {"detail": "repository not found"})
    assert (simulation.status_code, simulation.json()) == (404, {"detail": "simulation not found"})
    _validator_for("post", POST_SPEC, "404").validate(repository.json())
    _validator_for("get", GET_SPEC, "404").validate(simulation.json())


def test_a_second_simulation_is_409_with_the_active_id(client: TestClient) -> None:
    client.post(SIMULATIONS, json=VALID_BODY)

    response = client.post(SIMULATIONS, json=VALID_BODY)

    assert response.status_code == 409
    assert response.json() == {"detail": "active_simulation_exists", "id": str(FIRST_ID)}
    _validator_for("post", POST_SPEC, "409").validate(response.json())


def test_a_paused_daily_budget_is_409_without_an_id(
    client: TestClient, store: FakeRulesSimulations
) -> None:
    store.budget = (Decimal("1"), Decimal("0.51"))

    response = client.post(SIMULATIONS, json=VALID_BODY)

    assert (response.status_code, response.json()) == (409, {"detail": "budget_paused"})
    _validator_for("post", POST_SPEC, "409").validate(response.json())
    assert store.rows == {}


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (
            {"content": "x" * 65_537},
            {"detail": "content_too_large", "limit": 65_536, "actual": 65_537, "diagnostics": []},
        ),
        (
            {"path": "../app.py"},
            {"detail": "path_invalid", "limit": None, "actual": None, "diagnostics": []},
        ),
        (
            {"mode": "diff"},
            {"detail": "content_invalid", "limit": None, "actual": None, "diagnostics": []},
        ),
        (
            {"rulesMd": "```review-ignore\nsrc/[ab]\n```\n"},
            {
                "detail": "rules_invalid",
                "limit": None,
                "actual": None,
                "diagnostics": [
                    {
                        "code": "policy_ignore_pattern_invalid",
                        "message": (
                            "Invalid review-ignore mask: the character is reserved in a mask"
                        ),
                        "line": 2,
                        "column": 5,
                        "retryable": False,
                        "limit": None,
                        "actual": None,
                    }
                ],
            },
        ),
    ],
    ids=["content-too-large", "path-invalid", "not-a-diff", "rules-invalid"],
)
def test_a_refused_input_is_422_with_its_code(
    client: TestClient, store: FakeRulesSimulations, change: dict[str, str], expected: object
) -> None:
    response = client.post(SIMULATIONS, json={**VALID_BODY, **change})

    assert (response.status_code, response.json()) == (422, expected)
    _validator_for("post", POST_SPEC, "422").validate(response.json())
    assert store.rows == {}


@pytest.mark.parametrize(
    ("body", "error_type", "location"),
    [
        ({k: v for k, v in VALID_BODY.items() if k != "mode"}, "missing", ["body", "mode"]),
        ({**VALID_BODY, "mode": "patch"}, "enum", ["body", "mode"]),
        ({**VALID_BODY, "content": ""}, "string_too_short", ["body", "content"]),
        ({**VALID_BODY, "extra": "x"}, "extra_forbidden", ["body", "<unknown field>"]),
    ],
    ids=["missing-field", "unknown-mode", "empty-content", "unknown-field"],
)
def test_a_malformed_body_is_422_without_echoing_the_input(
    client: TestClient, body: dict[str, str], error_type: str, location: list[str]
) -> None:
    response = client.post(SIMULATIONS, json=body)

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert set(error) == {"type", "loc", "msg"}
    assert (error["type"], error["loc"]) == (error_type, location)
    _validator_for("post", POST_SPEC, "422").validate(response.json())


def test_64_kib_of_code_and_rules_reach_the_checks_instead_of_413(client: TestClient) -> None:
    body = {**VALID_BODY, "content": "x" * 65_537, "rulesMd": "y" * 65_536}

    response = client.post(
        SIMULATIONS,
        content=json.dumps(body).encode(),
        headers={"content-type": "application/json"},
    )

    assert (response.status_code, response.json()["detail"]) == (422, "content_too_large")


@pytest.mark.parametrize(
    "body",
    [
        {"mode": "code", "content": SECRET, "rulesMd": SECRET},
        {**VALID_BODY, "mode": SECRET, "content": SECRET, "rulesMd": SECRET},
        {**VALID_BODY, "content": SECRET * 4_000, "rulesMd": SECRET},
        {**VALID_BODY, "content": SECRET, "rulesMd": f"```review-ignore\n{SECRET}/[x]\n```\n"},
        {**VALID_BODY, "content": SECRET, "rulesMd": SECRET * 2_000},
        {**VALID_BODY, "content": SECRET, "rulesMd": f"# {SECRET}\n"},
    ],
    ids=["missing-path", "bad-mode", "content-too-large", "bad-mask", "tokens", "accepted"],
)
def test_pasted_code_and_rules_reach_neither_logs_nor_error_bodies(
    client: TestClient, caplog: pytest.LogCaptureFixture, body: dict[str, str]
) -> None:
    caplog.set_level(logging.DEBUG)

    first = client.post(SIMULATIONS, json=body)
    again = client.post(SIMULATIONS, json=body)
    other = client.post(f"/api/repos/{UUID(int=5)}/rules-simulations", json=body)

    for response in (first, again, other):
        assert response.status_code in {202, 404, 409, 422}
        assert SECRET not in response.text
    assert SECRET not in caplog.text
