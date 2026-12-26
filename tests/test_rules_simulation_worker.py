"""The worker side of a rules simulation (#311 Part 4): claim, review, deadline and outcome."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import traceback
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

import pytest

from app.modules.reviews.application.coverage_model import RunCoverage
from app.modules.reviews.application.coverage_schema import CoverageStatus
from app.modules.reviews.application.execute_rules_simulation import ExecuteRulesSimulation
from app.modules.reviews.application.llm import LlmCallFailed, LlmErrorCode
from app.modules.reviews.application.review_output import ReviewFinding, ReviewFindingV2
from app.modules.reviews.application.review_rules_simulation import SimulationReview
from app.modules.reviews.application.rules_simulation import (
    RulesSimulation,
    RulesSimulationRequest,
    RulesSimulationStatus,
    SimulationFinding,
    SimulationStopReason,
)
from app.modules.reviews.application.run_failures import RunFailure
from tests.rules_simulation_fakes import (
    PASTED_PATH,
    FakeSimulationJobs,
    SimulationJob,
    pasted,
    pasted_finding,
    running_simulation,
)

SECRET = "sk_sandbox_SECRET_4f1c"
CREATED_AT = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
NOW = CREATED_AT + timedelta(minutes=1)
QUEUED = dataclasses.replace(running_simulation(), status=RulesSimulationStatus.QUEUED)

type Review = Callable[[RulesSimulation, RulesSimulationRequest], Awaitable[SimulationReview]]


def _jobs(simulation: RulesSimulation = QUEUED) -> FakeSimulationJobs:
    return FakeSimulationJobs(SimulationJob(simulation, pasted(f"key = '{SECRET}'\n")))


class Reviewer:
    """The Part 3 use case, scripted; it must run while no transaction is open."""

    def __init__(self, jobs: FakeSimulationJobs, review: Review) -> None:
        self._jobs = jobs
        self._review = review
        self.requests: list[RulesSimulationRequest] = []

    async def execute(
        self, simulation: RulesSimulation, request: RulesSimulationRequest
    ) -> SimulationReview:
        assert not self._jobs.in_transaction, "a model call inside a database transaction"
        assert self._jobs.job.simulation.status is RulesSimulationStatus.RUNNING
        self.requests.append(request)
        return await self._review(simulation, request)


def _answering(
    *findings: ReviewFinding | ReviewFindingV2, stop_reason: SimulationStopReason | None = None
) -> Review:
    async def review(*_: object) -> SimulationReview:
        return SimulationReview(findings, RunCoverage(CoverageStatus.COMPLETE, 1), stop_reason)

    return review


def _failing(error: Exception) -> Review:
    async def review(*_: object) -> SimulationReview:
        raise error

    return review


async def _hanging(*_: object) -> SimulationReview:
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


def _run(
    jobs: FakeSimulationJobs, review: Review, *, now: datetime = NOW
) -> tuple[RulesSimulationStatus | None, Reviewer]:
    reviewer = Reviewer(jobs, review)
    use_case = ExecuteRulesSimulation(lambda: jobs, reviewer, now=lambda: now)
    return asyncio.run(use_case.execute(QUEUED.id)), reviewer


def test_a_queued_simulation_is_reviewed_and_keeps_its_findings() -> None:
    jobs = _jobs()
    first = ReviewFindingV2.model_validate(
        pasted_finding(4, start_line=2, suggestion="pass", rule_name=".review/rules.md")
    )
    second = ReviewFinding.model_validate(
        {key: value for key, value in pasted_finding(7).items() if key != "evidence_refs"}
    )

    outcome, reviewer = _run(jobs, _answering(first, second))

    expected = SimulationFinding(
        path=PASTED_PATH,
        line=4,
        start_line=2,
        severity="high",
        category="security",
        title="Problem on line 4",
        body="The environment is printed.",
        suggestion="pass",
        confidence=0.9,
        rule_name=".review/rules.md",
    )
    assert outcome is RulesSimulationStatus.SUCCEEDED
    assert jobs.job.simulation == dataclasses.replace(
        QUEUED,
        status=RulesSimulationStatus.SUCCEEDED,
        finished_at=NOW,
        findings=(
            expected,
            dataclasses.replace(
                expected,
                line=7,
                start_line=None,
                title="Problem on line 7",
                suggestion=None,
                rule_name=None,
            ),
        ),
    )
    assert reviewer.requests == [jobs.job.request]


def test_a_review_that_asked_no_model_keeps_its_reason() -> None:
    jobs = _jobs()

    _run(jobs, _answering(stop_reason="diff_too_large"))

    stored = jobs.job.simulation
    assert (stored.status, stored.findings, stored.stop_reason) == (
        RulesSimulationStatus.SUCCEEDED,
        (),
        "diff_too_large",
    )


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (LlmCallFailed(LlmErrorCode.TIMEOUT, SECRET), "llm_timeout"),
        (LlmCallFailed(LlmErrorCode.UNAVAILABLE, SECRET), "llm_unavailable"),
        (LlmCallFailed(LlmErrorCode.BUDGET_EXCEEDED, SECRET), "budget_exceeded"),
        (LlmCallFailed(LlmErrorCode.DEADLINE_EXCEEDED, SECRET), "deadline_exceeded"),
        # The page of the playground knows one code of a deadline (ui#187).
        (RunFailure("verification_deadline_exceeded", SECRET), "deadline_exceeded"),
        (ValueError(SECRET), "internal_error"),
        (TimeoutError(SECRET), "internal_error"),
    ],
    ids=lambda value: value if isinstance(value, str) else type(value).__name__,
)
def test_a_failed_review_keeps_its_code_and_no_text(
    caplog: pytest.LogCaptureFixture, error: Exception, code: str
) -> None:
    jobs = _jobs()

    with caplog.at_level(logging.DEBUG):
        outcome, _ = _run(jobs, _failing(error))

    assert outcome is RulesSimulationStatus.FAILED
    assert jobs.job.simulation == dataclasses.replace(
        QUEUED, status=RulesSimulationStatus.FAILED, error_code=code, finished_at=NOW
    )
    assert f"{QUEUED.id} failed: {code}" in caplog.text
    assert SECRET not in caplog.text
    assert not [record for record in caplog.records if SECRET in repr(vars(record))]


def test_a_review_still_running_at_the_deadline_is_stopped() -> None:
    jobs = _jobs()
    # 10 minutes from the creation, the wait in the queue included.
    now = CREATED_AT + timedelta(minutes=10) - timedelta(milliseconds=50)

    outcome, reviewer = _run(jobs, _hanging, now=now)

    assert outcome is RulesSimulationStatus.FAILED
    assert jobs.job.simulation.error_code == "deadline_exceeded"
    assert reviewer.requests


def test_a_simulation_taken_after_its_deadline_is_failed_without_a_review() -> None:
    jobs = _jobs()

    outcome, reviewer = _run(jobs, _answering(), now=CREATED_AT + timedelta(minutes=10))

    assert outcome is RulesSimulationStatus.FAILED
    assert jobs.job.simulation.error_code == "deadline_exceeded"
    assert reviewer.requests == []


@pytest.mark.parametrize(
    "simulation",
    [
        dataclasses.replace(QUEUED, status=RulesSimulationStatus.RUNNING),
        dataclasses.replace(QUEUED, status=RulesSimulationStatus.FAILED, error_code="llm_timeout"),
        dataclasses.replace(QUEUED, id=running_simulation().repository_id),
    ],
    ids=["left-running-by-a-dead-worker", "finished", "deleted"],
)
def test_a_redelivered_message_does_not_pay_for_a_second_review(
    simulation: RulesSimulation,
) -> None:
    jobs = _jobs(simulation)

    outcome, reviewer = _run(jobs, _answering())

    assert outcome is None
    assert jobs.job.simulation == simulation
    assert reviewer.requests == []


@pytest.mark.parametrize("fails", [False, True], ids=["result", "failure"])
def test_an_outcome_after_the_deadline_was_read_is_dropped(fails: bool) -> None:
    """``GET`` failed the simulation while the model still answered."""
    jobs = _jobs()
    overdue = dataclasses.replace(
        QUEUED,
        status=RulesSimulationStatus.FAILED,
        error_code="deadline_exceeded",
        finished_at=NOW,
    )

    async def review(*_: object) -> SimulationReview:
        jobs.job = dataclasses.replace(jobs.job, simulation=overdue)
        return await (_failing(ValueError()) if fails else _answering())(QUEUED, jobs.job.request)

    outcome, _ = _run(jobs, review)

    assert outcome is None
    assert jobs.job.simulation == overdue


def test_a_result_that_cannot_be_stored_fails_the_simulation(
    caplog: pytest.LogCaptureFixture,
) -> None:
    jobs = _jobs()
    jobs.refuse_result = RuntimeError(f"unsupported Unicode escape sequence near {SECRET}")

    outcome, _ = _run(jobs, _answering())

    assert outcome is RulesSimulationStatus.FAILED
    assert jobs.job.simulation.error_code == "internal_error"
    assert SECRET not in caplog.text


def test_an_outcome_the_database_refuses_is_raised_without_the_text_of_the_failure() -> None:
    """The consumer logs the error with its chain, and the first error quotes the provider."""
    jobs = _jobs()
    jobs.refuse_writes = RuntimeError("database is down")

    with pytest.raises(RuntimeError, match="database is down") as caught:
        _run(jobs, _failing(LlmCallFailed(LlmErrorCode.UNAVAILABLE, SECRET)))

    assert SECRET not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize("database_down", [False, True])
def test_a_stopped_worker_fails_the_simulation_and_stays_cancelled(database_down: bool) -> None:
    jobs = _jobs()

    async def scenario() -> None:
        reviewer = Reviewer(jobs, _hanging)
        use_case = ExecuteRulesSimulation(lambda: jobs, reviewer, now=lambda: NOW)
        task = asyncio.create_task(use_case.execute(QUEUED.id))
        while not reviewer.requests:
            await asyncio.sleep(0)
        if database_down:
            jobs.refuse_writes = RuntimeError("database is down")
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(scenario())

    stored = jobs.job.simulation
    assert (stored.status, stored.error_code) == (
        (RulesSimulationStatus.RUNNING, None)
        if database_down
        else (RulesSimulationStatus.FAILED, "internal_error")
    )
