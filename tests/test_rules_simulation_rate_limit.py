"""How often simulations start (#311 Part 6): 10 an hour per user, 20 per repository."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from app.bootstrap.reviews_api import get_create_rules_simulation
from app.main import app
from app.modules.reviews.application.rules_simulation import (
    ActiveRulesSimulationExists,
    CreateRulesSimulation,
    RulesSimulation,
    RulesSimulationBudgetPaused,
    RulesSimulationMode,
    RulesSimulationRateLimited,
    RulesSimulationRequest,
    RulesSimulationStatus,
)
from tests.openapi_contract import _validator_for
from tests.portal_test_client import authenticated_test_client
from tests.rules_simulation_fakes import CALLER_ID, VISIBLE_REPOSITORY_ID, FakeRulesSimulations

NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
ANOTHER_USER = 43
ANOTHER_REPOSITORY = UUID(int=9)
REQUEST = RulesSimulationRequest(
    repository_id=VISIBLE_REPOSITORY_ID,
    mode=RulesSimulationMode.CODE,
    path="src/app.py",
    content="print(1)\n",
    rules_md="",
)


class RecordingQueue:
    def __init__(self) -> None:
        self.published: list[UUID] = []

    async def publish_simulation(self, simulation_id: UUID) -> None:
        self.published.append(simulation_id)


def _add(
    store: FakeRulesSimulations,
    *ages: timedelta,
    user_id: int = CALLER_ID,
    repository_id: UUID = VISIBLE_REPOSITORY_ID,
    status: RulesSimulationStatus = RulesSimulationStatus.SUCCEEDED,
) -> None:
    """One simulation of ``user_id`` for each age, counted back from ``NOW``."""
    for age in ages:
        item = RulesSimulation(
            id=uuid4(),
            repository_id=repository_id,
            mode=RulesSimulationMode.CODE,
            path="src/app.py",
            status=status,
            error_code=None,
            created_at=NOW - age,
            finished_at=None,
        )
        store.rows[item.id] = (user_id, item)


async def _finish(store: FakeRulesSimulations, item: RulesSimulation) -> None:
    async with store as uow:
        await uow.fail_queued(item.id, "llm_unavailable", now=NOW)
        await uow.commit()


def _minutes(*ages: int) -> list[timedelta]:
    return [timedelta(minutes=age) for age in ages]


def _create(
    store: FakeRulesSimulations, *, at: datetime = NOW, queue: RecordingQueue | None = None
) -> RulesSimulation | None:
    return asyncio.run(CreateRulesSimulation(lambda: store, queue, now=lambda: at).execute(REQUEST))


def _retry_after(store: FakeRulesSimulations, *, at: datetime = NOW) -> int:
    with pytest.raises(RulesSimulationRateLimited, match="^simulation_rate_limited$") as caught:
        _create(store, at=at)
    return caught.value.retry_after


def test_a_user_starts_10_simulations_an_hour_over_all_repositories() -> None:
    store = FakeRulesSimulations()
    _add(store, *_minutes(52, 45, 40, 35, 30), repository_id=ANOTHER_REPOSITORY)
    _add(store, *_minutes(25, 20, 15, 12))

    tenth = _create(store)

    assert tenth is not None
    del store.rows[tenth.id]
    _add(store, *_minutes(0))
    assert _retry_after(store) == 480


def test_the_users_of_a_repository_start_20_simulations_an_hour_together() -> None:
    store = FakeRulesSimulations()
    _add(store, *_minutes(50, *range(10, 28)), user_id=ANOTHER_USER)

    twentieth = _create(store)

    assert twentieth is not None
    del store.rows[twentieth.id]
    _add(store, *_minutes(5), user_id=44)
    assert _retry_after(store) == 600


@pytest.mark.parametrize(
    ("oldest", "retry_after"),
    [
        (timedelta(minutes=52), 480),
        (timedelta(minutes=52, milliseconds=400), 480),
        (timedelta(minutes=59, seconds=59, milliseconds=999), 1),
    ],
    ids=["whole-seconds", "rounded-up", "less-than-a-second-left"],
)
def test_a_refused_user_gets_in_after_exactly_the_seconds_named(
    oldest: timedelta, retry_after: int
) -> None:
    store = FakeRulesSimulations()
    _add(store, oldest, *_minutes(*range(1, 10)))

    assert _retry_after(store) == retry_after
    assert _create(store, at=NOW + timedelta(seconds=retry_after)) is not None


def test_a_simulation_created_an_hour_ago_no_longer_counts() -> None:
    store = FakeRulesSimulations()
    _add(store, *_minutes(60, *range(1, 10)))

    assert _create(store) is not None


def test_a_caller_over_both_limits_waits_for_the_later_one() -> None:
    store = FakeRulesSimulations()
    _add(store, *_minutes(*range(21, 31)))
    _add(store, *_minutes(*range(41, 51)), user_id=ANOTHER_USER)

    # The repository has a place in 10 minutes, the caller in 30.
    assert _retry_after(store) == 1800


@pytest.mark.parametrize(
    "status", [RulesSimulationStatus.FAILED, RulesSimulationStatus.SUCCEEDED], ids=str
)
def test_a_finished_simulation_keeps_its_place_whatever_became_of_it(
    status: RulesSimulationStatus,
) -> None:
    store = FakeRulesSimulations()
    _add(store, *_minutes(*range(1, 11)), status=status)

    assert _retry_after(store) == 3000


def test_a_refused_simulation_is_neither_stored_nor_sent_nor_counted() -> None:
    store, queue = FakeRulesSimulations(), RecordingQueue()
    _add(store, *_minutes(*range(50, 41, -1)))

    tenth = _create(store, queue=queue)
    assert tenth is not None
    asyncio.run(_finish(store, tenth))
    for _ in range(3):
        with pytest.raises(RulesSimulationRateLimited):
            _create(store, queue=queue)

    assert len(store.rows) == 10
    assert queue.published == [tenth.id]


def test_the_rate_is_checked_after_the_active_simulation_and_the_budget() -> None:
    store = FakeRulesSimulations()
    store.budget = (Decimal("1"), Decimal("1"))
    _add(store, *_minutes(*range(1, 11)))

    with pytest.raises(RulesSimulationBudgetPaused):
        _create(store)

    _add(store, *_minutes(0), status=RulesSimulationStatus.QUEUED)
    with pytest.raises(ActiveRulesSimulationExists):
        _create(store)


def test_the_api_answers_429_with_the_seconds_to_wait() -> None:
    store = FakeRulesSimulations()
    _add(store, *_minutes(52, *range(1, 10)))
    use_case = CreateRulesSimulation(lambda: store, now=lambda: NOW)
    app.dependency_overrides[get_create_rules_simulation] = lambda: use_case
    try:
        response = authenticated_test_client(app).post(
            f"/api/repos/{VISIBLE_REPOSITORY_ID}/rules-simulations",
            json={"mode": "code", "path": "src/app.py", "content": "a = 1\n", "rulesMd": ""},
        )
    finally:
        app.dependency_overrides.clear()

    assert (response.status_code, response.json()) == (429, {"detail": "simulation_rate_limited"})
    assert response.headers["Retry-After"] == "480"
    _validator_for("post", "/api/repos/{repo_id}/rules-simulations", "429").validate(
        response.json()
    )
