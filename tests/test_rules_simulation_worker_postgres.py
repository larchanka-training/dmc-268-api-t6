"""The worker's store of rules simulations in PostgreSQL (#311 Part 4).

Opt-in: ``TEST_DATABASE_URL``. The use case runs on the real store and unit of work; the review
is scripted.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import logging
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy.ext.asyncio import async_sessionmaker

from alembic import command
from app.modules.auth.application.scope import AuthScope
from app.modules.reviews.application.coverage_model import RunCoverage
from app.modules.reviews.application.coverage_schema import CoverageStatus
from app.modules.reviews.application.execute_rules_simulation import ExecuteRulesSimulation
from app.modules.reviews.application.review_rules_simulation import SimulationReview
from app.modules.reviews.application.rules_simulation import (
    CreateRulesSimulation,
    GetRulesSimulation,
    RulesSimulation,
    RulesSimulationMode,
    RulesSimulationRequest,
    RulesSimulationStatus,
)
from app.modules.reviews.infrastructure.rules_simulation_jobs import (
    SqlAlchemySimulationJobUnitOfWork,
)
from app.modules.reviews.infrastructure.rules_simulation_store import (
    SqlAlchemyRulesSimulationUnitOfWork,
)
from tests.portal_postgres import REPO_A, WS_A, Env
from tests.rules_simulation_fakes import STORED_CONTEXT, STORED_FINDING
from tests.rules_simulation_postgres import run_scenario

pytest_plugins = ("tests.portal_postgres",)

pytestmark = pytest.mark.integration

_ALICE = AuthScope(42, (WS_A,))
_T0 = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
_SECRET = "sk-sandbox-SECRET-4f1c"
_REQUEST = RulesSimulationRequest(
    repository_id=REPO_A,
    mode=RulesSimulationMode.DIFF,
    path="src/app.py",
    content="@@ -1 +1 @@\n-a\n+b\n",
    rules_md="# Rules\n",
)


class _Reviewer:
    """Answers one finding with ``body``; ``answered`` holds the answer back until it is set."""

    def __init__(self, body: str = "The key is printed.") -> None:
        self._body = body
        self.lines: tuple[int, ...] = (4,)
        self.seen: list[tuple[RulesSimulation, RulesSimulationRequest]] = []
        self.answered = asyncio.Event()
        self.answered.set()

    async def execute(
        self, simulation: RulesSimulation, request: RulesSimulationRequest
    ) -> SimulationReview:
        self.seen.append((simulation, request))
        await self.answered.wait()
        return SimulationReview(
            tuple(
                dataclasses.replace(STORED_FINDING, line=line, body=self._body)
                for line in self.lines
            ),
            RunCoverage(CoverageStatus.COMPLETE, 1),
            context=STORED_CONTEXT,
        )


async def _created(factory: async_sessionmaker[Any]) -> RulesSimulation:
    created = await CreateRulesSimulation(
        partial(SqlAlchemyRulesSimulationUnitOfWork, factory, _ALICE), now=lambda: _T0
    ).execute(_REQUEST)
    assert created is not None
    return created


def _worker(factory: async_sessionmaker[Any], reviewer: _Reviewer) -> ExecuteRulesSimulation:
    return ExecuteRulesSimulation(
        partial(SqlAlchemySimulationJobUnitOfWork, factory),
        reviewer,
        now=lambda: _T0 + timedelta(minutes=1),
    )


async def _read(
    factory: async_sessionmaker[Any], simulation_id: UUID, after: timedelta = timedelta(minutes=2)
) -> RulesSimulation:
    read = await GetRulesSimulation(
        partial(SqlAlchemyRulesSimulationUnitOfWork, factory, _ALICE), now=lambda: _T0 + after
    ).execute(simulation_id)
    assert read is not None
    return read


def test_the_worker_reviews_what_was_posted_and_the_user_reads_the_result(
    portal_env: Env,
) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        created = await _created(factory)
        reviewer = _Reviewer()

        outcome = await _worker(factory, reviewer).execute(created.id)

        running = dataclasses.replace(created, status=RulesSimulationStatus.RUNNING)
        assert reviewer.seen == [(running, _REQUEST)]
        assert outcome is RulesSimulationStatus.SUCCEEDED
        assert await _read(factory, created.id) == dataclasses.replace(
            created,
            status=RulesSimulationStatus.SUCCEEDED,
            finished_at=_T0 + timedelta(minutes=1),
            findings=(dataclasses.replace(STORED_FINDING, body="The key is printed."),),
            context=STORED_CONTEXT,
        )

    run_scenario(portal_env, scenario)


@pytest.mark.parametrize("unstorable", ["\x00", "\ud800"], ids=["nul", "lone-surrogate"])
def test_an_answer_jsonb_cannot_hold_fails_the_simulation_without_its_text(
    portal_env: Env, caplog: pytest.LogCaptureFixture, unstorable: str
) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        created = await _created(factory)

        outcome = await _worker(factory, _Reviewer(f"{_SECRET}{unstorable}")).execute(created.id)

        read = await _read(factory, created.id)
        assert outcome is RulesSimulationStatus.FAILED
        assert (read.status, read.error_code) == ("failed", "internal_error")

    with caplog.at_level(logging.DEBUG):
        run_scenario(portal_env, scenario)
    assert _SECRET not in caplog.text


def test_a_message_delivered_twice_at_once_is_reviewed_once(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        created = await _created(factory)
        reviewer = _Reviewer()
        worker = _worker(factory, reviewer)

        outcomes = await asyncio.gather(worker.execute(created.id), worker.execute(created.id))

        assert set(outcomes) == {RulesSimulationStatus.SUCCEEDED, None}
        assert len(reviewer.seen) == 1

    run_scenario(portal_env, scenario)


def test_a_result_after_the_deadline_was_read_is_dropped(portal_env: Env) -> None:
    async def scenario(factory: async_sessionmaker[Any]) -> None:
        created = await _created(factory)
        reviewer = _Reviewer()
        reviewer.answered.clear()
        working = asyncio.create_task(_worker(factory, reviewer).execute(created.id))
        while not reviewer.seen:
            await asyncio.sleep(0.01)
        overdue = await _read(factory, created.id, after=timedelta(minutes=10))
        reviewer.answered.set()

        assert await working is None
        assert (overdue.status, overdue.error_code) == ("failed", "deadline_exceeded")
        assert await _read(factory, created.id, after=timedelta(minutes=11)) == overdue

    run_scenario(portal_env, scenario)


@pytest.mark.parametrize("empty", [False, True], ids=["findings", "no-findings"])
def test_a_downgrade_leaves_results_the_previous_code_reads(portal_env: Env, empty: bool) -> None:
    kept = {
        key: value
        for key, value in dataclasses.asdict(STORED_FINDING).items()
        if key not in {"verification", "requirement_refs"}
    }

    async def scenario(factory: async_sessionmaker[Any]) -> None:
        created = await _created(factory)
        reviewer = _Reviewer(STORED_FINDING.body)
        reviewer.lines = () if empty else (4, 7)
        await _worker(factory, reviewer).execute(created.id)

    run_scenario(portal_env, scenario)
    engine = create_engine(portal_env.database_url)
    with contextlib.closing(engine.connect()) as connection:
        connection.execute(text(f'SET search_path TO "{portal_env.schema}"'))
        connection.commit()
        config = Config("alembic.ini")
        config.attributes["connection"] = connection
        command.downgrade(config, "20261226_0079")
        stored = connection.scalar(text("SELECT findings FROM rules_simulations"))
        command.upgrade(config, "head")
        connection.commit()
    engine.dispose()

    assert stored == ([] if empty else [kept, {**kept, "line": 7}])
