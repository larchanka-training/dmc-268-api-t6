"""Rules playground simulations in PostgreSQL (#311): the store and the daily budget.

Opt-in: ``TEST_DATABASE_URL``. The use cases run on the real store and unit of work.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.modules.analytics.infrastructure.usage_ledger import SqlAlchemyUsageLedger, UsageSource
from app.modules.auth.application.scope import AuthScope
from app.modules.reviews.application.handle_review_run import (
    ClaimedAttempt,
    DeliveryOutcome,
    HandleReviewRun,
)
from app.modules.reviews.application.llm import LlmUsage, RunCallContext
from app.modules.reviews.application.rules_simulation import (
    ActiveRulesSimulationExists,
    CreateRulesSimulation,
    GetRulesSimulation,
    RulesSimulationBudgetPaused,
    RulesSimulationMode,
    RulesSimulationRequest,
    RulesSimulationStatus,
    SimulationFinding,
    SimulationUsage,
)
from app.modules.reviews.infrastructure.rules_simulation_store import (
    RulesSimulationStoreError,
    SqlAlchemyRulesSimulationStore,
    SqlAlchemyRulesSimulationUnitOfWork,
)
from app.modules.reviews.infrastructure.run_lifecycle_store import (
    SqlAlchemyRunLifecycleUnitOfWork,
)
from tests.portal_postgres import (
    REPO_A,
    REPO_B,
    RUN_ATTEMPTED,
    RUN_B,
    RUN_DONE,
    WS_A,
    WS_B,
    Env,
    api,
)
from tests.review_run_worker_fakes import RetryQueue
from tests.rules_simulation_postgres import SIMULATION, run_scenario, store_simulation

pytest_plugins = ("tests.portal_postgres",)

pytestmark = pytest.mark.integration

_ALICE = AuthScope(42, (WS_A,))
_BOB = AuthScope(43, (WS_A,))
_T0 = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
_SECRET = "sk-sandbox-SECRET-4f1c"
# Without the verdict and its requirements: stored before they were kept.
_STORED_FINDING: dict[str, Any] = {
    "path": "src/app.py",
    "line": 3,
    "start_line": 1,
    "severity": "high",
    "category": "security",
    "title": "Prints a secret",
    "body": "The key is printed.",
    "suggestion": None,
    "confidence": 0.9,
    "rule_name": ".review/rules.md",
}


def _request(repository_id: UUID = REPO_A, content: str = "print(1)\n") -> RulesSimulationRequest:
    return RulesSimulationRequest(
        repository_id=repository_id,
        mode=RulesSimulationMode.CODE,
        path="src/app.py",
        content=content,
        rules_md="```review-ignore\ngenerated/**\n```\n",
    )


def _create(
    factory: async_sessionmaker[Any], scope: AuthScope, at: datetime
) -> CreateRulesSimulation:
    return CreateRulesSimulation(
        partial(SqlAlchemyRulesSimulationUnitOfWork, factory, scope), now=lambda: at
    )


def _get(factory: async_sessionmaker[Any], scope: AuthScope, at: datetime) -> GetRulesSimulation:
    return GetRulesSimulation(
        partial(SqlAlchemyRulesSimulationUnitOfWork, factory, scope), now=lambda: at
    )


async def _rows(factory: async_sessionmaker[Any]) -> list[Any]:
    async with factory() as session:
        result = await session.execute(
            text(
                "SELECT id, repository_id, github_user_id, mode, path, content, rules_md, "
                "status, error_code, created_at, finished_at FROM rules_simulations "
                "ORDER BY created_at, id"
            )
        )
        return list(result)


async def _add_bob(factory: async_sessionmaker[Any]) -> None:
    """User 43 sees repository A, as user 42 does."""
    async with factory() as session:
        await session.execute(
            text("INSERT INTO github_user_profiles (id, login, name) VALUES (43, 'bob', 'bob')")
        )
        await session.execute(
            text(
                "INSERT INTO github_user_workspace_access (github_user_id, workspace_id) "
                "VALUES (43, :ws)"
            ),
            {"ws": WS_A},
        )
        await session.execute(
            text(
                "INSERT INTO github_user_repository_access (github_user_id, "
                "provider_installation_id, repository_external_id) "
                "SELECT 43, provider_installation_id, external_id FROM repositories WHERE id = :id"
            ),
            {"id": REPO_A},
        )
        await session.commit()


async def _set_status(
    factory: async_sessionmaker[Any],
    simulation_id: UUID,
    status: str,
    finished_at: datetime | None = None,
    error_code: str | None = None,
) -> None:
    """Move a stored simulation on, as the worker does: to running or finished."""
    async with factory() as session:
        await session.execute(
            text(
                "UPDATE rules_simulations SET status = CAST(:status AS rules_simulation_status), "
                "finished_at = :finished_at, error_code = :error_code, "
                "findings = CAST(:findings AS jsonb) WHERE id = :id"
            ),
            {
                "status": status,
                "finished_at": finished_at,
                "error_code": error_code,
                "findings": json.dumps([_STORED_FINDING]) if status == "succeeded" else None,
                "id": simulation_id,
            },
        )
        await session.commit()


def test_a_simulation_is_stored_queued_with_its_input_and_read_back(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        created = await _create(factory, _ALICE, _T0).execute(_request())
        assert created is not None
        read = await _get(factory, _ALICE, _T0 + timedelta(minutes=1)).execute(created.id)
        [row] = await _rows(factory)

        assert read == created
        assert (created.status, created.created_at, created.finished_at) == (
            RulesSimulationStatus.QUEUED,
            _T0,
            None,
        )
        assert tuple(row) == (
            created.id,
            REPO_A,
            42,
            "code",
            "src/app.py",
            "print(1)\n",
            "```review-ignore\ngenerated/**\n```\n",
            "queued",
            None,
            _T0,
            None,
        )

    run_scenario(portal_env, scenario)


@pytest.mark.parametrize("repository_id", [REPO_B, UUID(int=5)], ids=["other-workspace", "unknown"])
def test_a_repository_the_caller_cannot_see_stores_nothing(
    portal_env: Env, repository_id: UUID
) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        created = await _create(factory, _ALICE, _T0).execute(_request(repository_id))

        assert created is None
        assert await _rows(factory) == []

    run_scenario(portal_env, scenario)


def test_one_active_simulation_per_user_and_the_refusal_names_it(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await _add_bob(factory)
        first = await _create(factory, _ALICE, _T0).execute(_request())
        assert first is not None

        with pytest.raises(ActiveRulesSimulationExists) as caught:
            await _create(factory, _ALICE, _T0 + timedelta(seconds=599)).execute(_request())
        bobs = await _create(factory, _BOB, _T0).execute(_request())

        assert caught.value.simulation_id == first.id
        assert bobs is not None
        assert len(await _rows(factory)) == 2

    run_scenario(portal_env, scenario)


def test_two_simultaneous_creates_store_one_and_refuse_the_other(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        results = await asyncio.gather(
            _create(factory, _ALICE, _T0).execute(_request()),
            _create(factory, _ALICE, _T0).execute(_request()),
            return_exceptions=True,
        )
        [row] = await _rows(factory)

        refused = [item for item in results if isinstance(item, ActiveRulesSimulationExists)]
        created = [item for item in results if not isinstance(item, BaseException)]
        assert len(refused) == len(created) == 1
        assert refused[0].simulation_id == row.id

    run_scenario(portal_env, scenario)


@pytest.mark.parametrize("taken", [False, True], ids=["refused", "taken-by-a-worker"])
def test_a_refused_message_fails_the_simulation_no_worker_took(
    portal_env: Env, taken: bool
) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        class RefusingQueue:
            async def publish_simulation(self, simulation_id: UUID) -> None:
                if taken:
                    await _set_status(factory, simulation_id, "running")
                raise ConnectionError

        unit = partial(SqlAlchemyRulesSimulationUnitOfWork, factory, _ALICE)
        created = await CreateRulesSimulation(unit, RefusingQueue(), now=lambda: _T0).execute(
            _request()
        )
        [row] = await _rows(factory)

        assert created is not None and created.status is RulesSimulationStatus.QUEUED
        assert (row.id, row.status, row.error_code) == (
            (created.id, "running", None) if taken else (created.id, "failed", "internal_error")
        )

    run_scenario(portal_env, scenario)


def test_an_overdue_simulation_reads_as_failed_and_frees_the_user(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        first = await _create(factory, _ALICE, _T0).execute(_request())
        assert first is not None
        deadline = _T0 + timedelta(minutes=10)

        before = await _get(factory, _ALICE, deadline - timedelta(seconds=1)).execute(first.id)
        at = await _get(factory, _ALICE, deadline).execute(first.id)
        second = await _create(factory, _ALICE, deadline).execute(_request())

        assert before is not None and before.status is RulesSimulationStatus.QUEUED
        assert at is not None
        assert (at.status, at.error_code, at.finished_at) == (
            RulesSimulationStatus.FAILED,
            "deadline_exceeded",
            deadline,
        )
        assert second is not None and second.status is RulesSimulationStatus.QUEUED

    run_scenario(portal_env, scenario)


def test_a_create_after_the_deadline_fails_the_overdue_one_itself(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        first = await _create(factory, _ALICE, _T0).execute(_request())
        assert first is not None

        second = await _create(factory, _ALICE, _T0 + timedelta(minutes=10)).execute(_request())
        statuses = [(row.id, row.status, row.error_code) for row in await _rows(factory)]

        assert second is not None
        assert statuses == [
            (first.id, "failed", "deadline_exceeded"),
            (second.id, "queued", None),
        ]

    run_scenario(portal_env, scenario)


def test_a_running_simulation_is_active_until_its_deadline(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        first = await _create(factory, _ALICE, _T0).execute(_request())
        assert first is not None
        await _set_status(factory, first.id, "running")
        deadline = _T0 + timedelta(minutes=10)

        with pytest.raises(ActiveRulesSimulationExists) as caught:
            await _create(factory, _ALICE, deadline - timedelta(seconds=1)).execute(_request())
        before = await _get(factory, _ALICE, deadline - timedelta(seconds=1)).execute(first.id)
        at = await _get(factory, _ALICE, deadline).execute(first.id)
        second = await _create(factory, _ALICE, deadline).execute(_request())

        assert caught.value.simulation_id == first.id
        assert before is not None and before.status is RulesSimulationStatus.RUNNING
        assert at is not None
        assert (at.status, at.error_code, at.finished_at) == (
            RulesSimulationStatus.FAILED,
            "deadline_exceeded",
            deadline,
        )
        assert second is not None and second.status is RulesSimulationStatus.QUEUED

    run_scenario(portal_env, scenario)


def test_a_create_after_the_deadline_fails_an_overdue_running_one(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        first = await _create(factory, _ALICE, _T0).execute(_request())
        assert first is not None
        await _set_status(factory, first.id, "running")

        second = await _create(factory, _ALICE, _T0 + timedelta(minutes=10)).execute(_request())
        statuses = [(row.id, row.status, row.error_code) for row in await _rows(factory)]

        assert second is not None
        assert statuses == [
            (first.id, "failed", "deadline_exceeded"),
            (second.id, "queued", None),
        ]

    run_scenario(portal_env, scenario)


def test_a_succeeded_simulation_is_neither_active_nor_failed_later(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        first = await _create(factory, _ALICE, _T0).execute(_request())
        assert first is not None
        finished = _T0 + timedelta(seconds=30)
        await _set_status(factory, first.id, "succeeded", finished_at=finished)

        second = await _create(factory, _ALICE, _T0 + timedelta(minutes=1)).execute(_request())
        read = await _get(factory, _ALICE, _T0 + timedelta(minutes=11)).execute(first.id)

        assert second is not None and second.status is RulesSimulationStatus.QUEUED
        assert read is not None
        assert (read.status, read.error_code, read.finished_at) == (
            RulesSimulationStatus.SUCCEEDED,
            None,
            finished,
        )
        assert read.findings == (SimulationFinding(**_STORED_FINDING),)

    run_scenario(portal_env, scenario)


@pytest.mark.parametrize(
    ("status", "error_code"),
    [("running", None), ("succeeded", None), ("failed", "llm_timeout")],
)
def test_a_simulation_reads_with_the_spend_of_its_own_calls(
    portal_env: Env, status: str, error_code: str | None
) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        created = await _create(factory, _ALICE, _T0).execute(_request())
        assert created is not None and created.usage == SimulationUsage()
        finished = None if status == "running" else _T0 + timedelta(seconds=30)
        await _set_status(factory, created.id, status, finished, error_code)
        await store_simulation(factory, SIMULATION, user_id=43)
        simulations = SqlAlchemyUsageLedger(factory, source=UsageSource.RULES_SIMULATION)
        for ledger, owner, usage in (
            (
                simulations,
                created.id,
                LlmUsage("router", "m", "review", 700, 40, 0, Decimal("0.01")),
            ),
            (
                simulations,
                created.id,
                LlmUsage("router", "m", "verify", 300, 2, 0, Decimal("0.002")),
            ),
            (simulations, SIMULATION, LlmUsage("router", "m", "review", 9, 9, 0, Decimal("9"))),
            (
                SqlAlchemyUsageLedger(factory),
                RUN_DONE,
                LlmUsage("r", "m", "review", 8, 8, 0, Decimal(8)),
            ),
        ):
            await ledger.record(RunCallContext(owner, WS_A, 1, "fast", datetime.now(UTC)), usage)

        read = await _get(factory, _ALICE, _T0 + timedelta(minutes=1)).execute(created.id)

        assert read is not None
        assert (read.status, read.usage) == (
            status,
            SimulationUsage(tokens_in=1000, tokens_out=42, cost_usd=Decimal("0.012")),
        )

    run_scenario(portal_env, scenario)


@pytest.mark.parametrize(
    ("changes", "constraint"),
    [
        ("status = 'succeeded', finished_at = now()", "ck_rules_simulations_findings"),
        ("findings = '[]'", "ck_rules_simulations_findings"),
        ("stop_reason = 'diff_too_large'", "ck_rules_simulations_stop_reason"),
        (
            "status = 'succeeded', finished_at = now(), findings = '[]', stop_reason = 'other'",
            "ck_rules_simulations_stop_reason",
        ),
        ("context = '{}'", "ck_rules_simulations_context"),
    ],
    ids=[
        "succeeded-without",
        "result-while-queued",
        "reason-while-queued",
        "unknown-reason",
        "context-while-queued",
    ],
)
def test_only_a_succeeded_simulation_holds_a_result(
    portal_env: Env, changes: str, constraint: str
) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await _create(factory, _ALICE, _T0).execute(_request())
        async with factory() as session:
            with pytest.raises(IntegrityError, match=constraint):
                await session.execute(text(f"UPDATE rules_simulations SET {changes}"))

    run_scenario(portal_env, scenario)


@pytest.mark.parametrize(
    "reader", [_BOB, AuthScope(42, (WS_B,))], ids=["other-user", "repository-not-visible"]
)
def test_a_simulation_is_read_only_by_its_user_while_the_repository_is_visible(
    portal_env: Env, reader: AuthScope
) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await _add_bob(factory)
        first = await _create(factory, _ALICE, _T0).execute(_request())
        assert first is not None

        assert await _get(factory, reader, _T0).execute(first.id) is None

    run_scenario(portal_env, scenario)


def test_a_failed_insert_does_not_carry_the_pasted_input(portal_env: Env) -> None:
    """A database error names parameters; the pasted code must not reach a log through it."""

    async def scenario(factory: async_sessionmaker[Any]) -> None:
        async with factory() as session:
            store = SqlAlchemyRulesSimulationStore(session, _ALICE)
            # Over the CHECK limit: only a store reached without the use case's checks.
            request = _request(content=_SECRET + "x" * 65_536)
            with pytest.raises(RulesSimulationStoreError) as caught:
                await store.create(UUID(int=9), request, created_at=_T0)

        error = caught.value
        assert _SECRET not in str(error)
        assert error.__cause__ is None
        assert error.__suppress_context__

    run_scenario(portal_env, scenario)


def test_the_endpoints_run_on_the_real_store(portal_env: Env) -> None:
    body = {"mode": "diff", "path": "src/app.py", "content": "@@ -1 +1 @@\n-a\n+b\n", "rulesMd": ""}
    with api(portal_env, _ALICE) as (client, _):
        created = client.post(f"/api/repos/{REPO_A}/rules-simulations", json=body)
        read = client.get(f"/api/rules-simulations/{created.json()['id']}")
        again = client.post(f"/api/repos/{REPO_A}/rules-simulations", json=body)
        other = client.post(f"/api/repos/{REPO_B}/rules-simulations", json=body)

    assert created.status_code == 202
    assert (read.status_code, read.json()) == (200, created.json())
    assert read.json()["status"] == "queued"
    assert (again.status_code, again.json()) == (
        409,
        {"detail": "active_simulation_exists", "id": created.json()["id"]},
    )
    assert (other.status_code, other.json()) == (404, {"detail": "repository not found"})


async def _spend(
    factory: async_sessionmaker[Any], *, daily: str, run: str, simulation: str
) -> None:
    """Set Workspace A's daily budget and record today's spend of a run and of a simulation."""
    async with factory.begin() as session:
        await session.execute(
            text("UPDATE workspaces SET daily_budget_usd = :daily WHERE id = :id"),
            {"daily": Decimal(daily), "id": WS_A},
        )
    await store_simulation(factory, SIMULATION, user_id=43)
    for ledger, owner, cost in (
        (SqlAlchemyUsageLedger(factory), RUN_DONE, run),
        (
            SqlAlchemyUsageLedger(factory, source=UsageSource.RULES_SIMULATION),
            SIMULATION,
            simulation,
        ),
    ):
        await ledger.record(
            RunCallContext(owner, WS_A, 1, "fast", datetime.now(UTC)),
            LlmUsage("router", "model", "review", 1, 1, 0, Decimal(cost)),
        )


@pytest.mark.parametrize(
    ("simulation", "state", "reason"),
    [("0.30", "running", None), ("0.31", "skipped", "budget_paused")],
)
def test_the_spend_of_simulations_pauses_the_reviews_of_the_workspace(
    portal_env: Env, simulation: str, state: str, reason: str | None
) -> None:
    """$1.00 a day: $0.20 of a run and $0.30 of a simulation leave exactly the $0.50 needed."""

    async def pipeline(claimed: ClaimedAttempt) -> bool:
        return True

    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await _spend(factory, daily="1", run="0.20", simulation=simulation)
        guard = HandleReviewRun(
            uow_factory=lambda: SqlAlchemyRunLifecycleUnitOfWork(factory),
            pipeline=pipeline,
            retry_queue=RetryQueue(),
            check_runs=None,
            worker_id="issue311-test",
        )

        assert await guard.execute(RUN_ATTEMPTED) is DeliveryOutcome.ACK

        async with factory() as session:
            row = await session.execute(
                text("SELECT state, error_code FROM runs WHERE id = :id"), {"id": RUN_ATTEMPTED}
            )
            assert tuple(row.one()) == (state, reason)

    run_scenario(portal_env, scenario)


def test_an_unseen_repository_has_no_daily_budget(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        async with factory() as session:
            store = SqlAlchemyRulesSimulationStore(session, _ALICE)
            assert await store.daily_budget(REPO_B, now=datetime.now(UTC)) is None
            seen = await store.daily_budget(REPO_A, now=datetime.now(UTC))
            assert seen == (Decimal(0), Decimal(0))

    run_scenario(portal_env, scenario)


@pytest.mark.parametrize(
    ("simulation", "day", "accepted"),
    [("0.30", 0, True), ("0.31", 0, False), ("0.31", 1, True)],
    ids=["half-a-dollar-left", "less-left", "the-next-utc-day"],
)
def test_a_create_reads_the_spend_of_the_repositorys_workspace_today(
    portal_env: Env, simulation: str, day: int, accepted: bool
) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        await _spend(factory, daily="1", run="0.20", simulation=simulation)
        # Another Workspace has its own budget, and its spend is not counted here.
        await SqlAlchemyUsageLedger(factory).record(
            RunCallContext(RUN_B, WS_B, 1, "fast", datetime.now(UTC)),
            LlmUsage("router", "model", "review", 1, 1, 0, Decimal("5")),
        )
        create = _create(factory, _ALICE, datetime.now(UTC) + timedelta(days=day))

        if accepted:
            assert await create.execute(_request()) is not None
        else:
            with pytest.raises(RulesSimulationBudgetPaused):
                await create.execute(_request())

        alice = [row for row in await _rows(factory) if row.github_user_id == _ALICE.user_id]
        assert len(alice) == (1 if accepted else 0)

    run_scenario(portal_env, scenario)
