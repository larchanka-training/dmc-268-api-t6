"""Review simulations of the rules playground (#311): pasted code reviewed under pasted rules.

Every refusal happens before a model call. The pasted code and rules are never logged or
quoted in an error: a rules diagnostic names a line and a column, never the text there.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from math import ceil
from typing import Literal, Protocol
from uuid import UUID, uuid4

from app.common.application.unit_of_work import UnitOfWork
from app.modules.reviews.application.claim_verifier import VerificationStatus
from app.modules.reviews.application.daily_budget import daily_budget_paused
from app.modules.reviews.application.diff_map import is_supported_path
from app.modules.reviews.application.llm import RunCallContext
from app.modules.reviews.application.pasted_change import git_blob_oid, pasted_diff
from app.modules.reviews.application.policy_documents import missing_document, normalize_document
from app.modules.reviews.application.policy_errors import PolicyError, PolicyErrorCode
from app.modules.reviews.application.policy_snapshot import (
    AGENTS_DOCUMENT_PATH,
    DEFAULT_MAX_POLICY_TOKENS,
    RULES_DOCUMENT_PATH,
)
from app.modules.reviews.application.prompt_budget import (
    policy_document_tokens,
    token_counter_for,
)
from app.modules.reviews.application.review_ignore import parse_review_ignore
from app.modules.reviews.application.review_output import Category, Severity
from app.modules.reviews.application.unified_diff import UnifiedDiffError

_LOGGER = logging.getLogger(__name__)

MAX_CONTENT_BYTES = 65_536
# The counter a fast run pins today (``app/worker.py``); the run that executes the
# simulation checks the budget again with the counter of its own profile.
SIMULATION_COUNTER_VERSION = "counter/v2"
# A simulation not finished this long after its creation has failed and is no longer active.
SIMULATION_DEADLINE = timedelta(minutes=10)
DEADLINE_EXCEEDED = "deadline_exceeded"
# How many simulations start within the window (INCREMENTAL_REVIEW_AND_LIMITS_SPEC §7.4.2).
SIMULATION_RATE_WINDOW = timedelta(hours=1)
MAX_SIMULATIONS_PER_USER = 10
MAX_SIMULATIONS_PER_REPOSITORY = 20
# Bounds the retries when a concurrent create wins the insert; the next round names its id.
_CREATE_ATTEMPTS = 3


class RulesSimulationMode(StrEnum):
    CODE = "code"
    DIFF = "diff"


class RulesSimulationStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


ACTIVE_SIMULATION_STATUSES = frozenset(
    {RulesSimulationStatus.QUEUED, RulesSimulationStatus.RUNNING}
)


# Why no model was asked: a ``context.build`` reason of a run.
SimulationStopReason = Literal["all_changes_ignored", "diff_too_large"]


@dataclass(frozen=True)
class SimulationRequirement:
    """Lines a verdict rests on: of ``rules_md``, or, with a ``check_id``, of the defaults block
    the verifier was given."""

    start_line: int
    end_line: int
    check_id: str | None


@dataclass(frozen=True)
class SimulationFinding:
    """A finding on the pasted file; a line of a diff is one of its right side.

    ``verification`` and ``requirement_refs`` are what the verifier answered; both are ``None``
    when it was not asked, and for a simulation stored before they were kept.
    """

    path: str
    line: int
    start_line: int | None
    severity: Severity
    category: Category
    title: str
    body: str
    suggestion: str | None
    confidence: float
    rule_name: str | None
    verification: VerificationStatus | None = None
    requirement_refs: tuple[SimulationRequirement, ...] | None = None


@dataclass(frozen=True)
class SimulationRules:
    """Rules the review prompt held: ``.review/rules.md`` or ``service-defaults``."""

    source: str
    # Of the raw bytes for the file, as ``rules-status`` has it; of the rule set for defaults.
    checksum: str


@dataclass(frozen=True)
class SimulationContext:
    """What the review model was given of the paste.

    ``tokens`` is the size of its prompt; the spend also has the verifier and repeated calls.
    ``symbols`` and ``imports`` are of the shown lines, ``None`` when the paste was not parsed.
    """

    language: str | None
    tokens: int
    rules: tuple[SimulationRules, ...]
    symbols: tuple[str, ...] | None
    imports: tuple[str, ...] | None


@dataclass(frozen=True)
class SimulationUsage:
    """What the model calls of a simulation took so far, whatever its status."""

    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: Decimal = Decimal(0)


@dataclass(frozen=True)
class RulesSimulation:
    """What the caller reads back; the pasted code and rules are not part of it.

    ``findings`` is ``None`` until the simulation has succeeded; empty with a ``stop_reason``
    means that no model saw the code, not that the code is clean. ``context`` is ``None`` then,
    and for a simulation stored before it was kept.
    """

    id: UUID
    repository_id: UUID
    mode: RulesSimulationMode
    path: str
    status: RulesSimulationStatus
    error_code: str | None
    created_at: datetime
    finished_at: datetime | None
    findings: tuple[SimulationFinding, ...] | None = None
    stop_reason: SimulationStopReason | None = None
    context: SimulationContext | None = None
    usage: SimulationUsage = SimulationUsage()


def simulation_call_context(simulation: RulesSimulation, workspace_id: UUID) -> RunCallContext:
    """What ``build_simulation_gateway`` needs of a simulation; its id stands for a run's.

    The limits are those of a fast run. A simulation has one attempt, so the call cap and the
    cost limit cover all of it.
    """
    return RunCallContext(
        run_id=simulation.id,
        workspace_id=workspace_id,
        attempt=1,
        engine="fast",
        deadline=simulation.created_at + SIMULATION_DEADLINE,
    )


@dataclass(frozen=True)
class RulesSimulationRequest:
    """``rules_md`` takes the role of ``.review/rules.md``; empty means service defaults only."""

    repository_id: UUID
    mode: RulesSimulationMode
    path: str
    content: str
    rules_md: str


@dataclass(frozen=True)
class RulesInputDiagnostic:
    """An RFS §9 diagnostic of the posted rules; the message has no location and no quote."""

    code: str
    message: str
    line: int | None
    column: int | None
    retryable: bool
    limit: int | None
    actual: int | None

    @classmethod
    def from_error(cls, error: PolicyError) -> RulesInputDiagnostic:
        return cls(
            code=error.code.value,
            message=error.safe_message,
            line=error.line,
            column=error.column,
            retryable=error.retryable,
            limit=error.limit,
            actual=error.actual,
        )


RulesSimulationRejectionCode = Literal[
    "path_invalid", "content_invalid", "content_too_large", "rules_invalid"
]


class RulesSimulationRejected(Exception):
    """A refused input; the exception text is the code alone."""

    def __init__(
        self,
        code: RulesSimulationRejectionCode,
        *,
        limit: int | None = None,
        actual: int | None = None,
        diagnostics: tuple[RulesInputDiagnostic, ...] = (),
    ) -> None:
        super().__init__(code)
        self.code = code
        self.limit = limit
        self.actual = actual
        self.diagnostics = diagnostics


class ActiveRulesSimulationExists(Exception):
    """The caller already has a ``queued`` or ``running`` simulation: one at a time."""

    def __init__(self, simulation_id: UUID) -> None:
        super().__init__("active_simulation_exists")
        self.simulation_id = simulation_id


class RulesSimulationBudgetPaused(Exception):
    """The rest of the Workspace's daily budget is below the fast run limit, as for a run."""

    def __init__(self) -> None:
        super().__init__("budget_paused")


class RulesSimulationRateLimited(Exception):
    """Too many simulations of the caller, or in the repository, within the last hour."""

    def __init__(self, retry_after: int) -> None:
        super().__init__("simulation_rate_limited")
        self.retry_after = retry_after


@dataclass(frozen=True)
class SimulationWindow:
    """How many simulations a window holds, and when the oldest of them was created."""

    count: int
    oldest: datetime | None


class RulesSimulationStore(Protocol):
    """The caller's simulations in repositories the caller can see; flushes, never commits."""

    async def repository_visible(self, repository_id: UUID) -> bool: ...

    async def daily_budget(
        self, repository_id: UUID, *, now: datetime
    ) -> tuple[Decimal, Decimal] | None:
        """The daily budget of the repository's Workspace and its spend of the UTC day, in USD.

        ``None`` when the caller does not see the repository, or no longer does.
        """
        ...

    async def created_since(
        self, repository_id: UUID, since: datetime
    ) -> tuple[SimulationWindow, SimulationWindow]:
        """The simulations created after ``since``, whatever became of them: the caller's own in
        any repository, and those of any user in this repository.

        Other creates in the repository wait here until this transaction ends, so that two of
        them never take the same last place.
        """
        ...

    async def expire_overdue(self, *, cutoff: datetime, now: datetime) -> None:
        """Fail the caller's active simulations created at or before ``cutoff``."""
        ...

    async def create(
        self, simulation_id: UUID, request: RulesSimulationRequest, *, created_at: datetime
    ) -> RulesSimulation | None:
        """Store a ``queued`` simulation; ``None`` when the caller already has an active one."""
        ...

    async def fail_queued(self, simulation_id: UUID, error_code: str, *, now: datetime) -> None:
        """Fail the caller's simulation unless a worker already took it."""
        ...

    async def active_id(self) -> UUID | None: ...

    async def get(self, simulation_id: UUID) -> RulesSimulation | None: ...


class RulesSimulationUnitOfWork(UnitOfWork, Protocol):
    @property
    def simulations(self) -> RulesSimulationStore: ...


class RulesSimulationQueue(Protocol):
    async def publish_simulation(self, simulation_id: UUID) -> None:
        """Return only after the broker confirmed the ``review.simulation/v1`` message."""
        ...


class CreateRulesSimulation:
    """Store a checked input as ``queued`` and send it to the worker; ``None`` is an unseen
    repository.

    An overdue simulation of the caller is failed first, so it never blocks a new one. An
    active one is named before the budget is checked (INCREMENTAL_REVIEW_AND_LIMITS_SPEC
    §7.4.2): it may itself have spent the budget, and the caller waits for it. The rate comes
    last: only a simulation that nothing else refuses waits for other creates in the repository.

    Nothing sends a lost message again. A simulation the broker did not take is failed at once,
    or it would block its user until the deadline; without a ``queue`` (no RabbitMQ) it waits
    for that deadline.
    """

    def __init__(
        self,
        uow_factory: Callable[[], RulesSimulationUnitOfWork],
        queue: RulesSimulationQueue | None = None,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        new_id: Callable[[], UUID] = uuid4,
    ) -> None:
        self._uow_factory = uow_factory
        self._queue = queue
        self._now = now
        self._new_id = new_id

    async def execute(self, request: RulesSimulationRequest) -> RulesSimulation | None:
        check_simulation_input(request)
        created = await self._create(request)
        if created is not None and self._queue is not None:
            try:
                await self._queue.publish_simulation(created.id)
            except Exception:
                _LOGGER.exception("Rules simulation %s did not reach the worker", created.id)
                async with self._uow_factory() as uow:
                    await uow.simulations.fail_queued(created.id, "internal_error", now=self._now())
                    await uow.commit()
        return created

    async def _create(self, request: RulesSimulationRequest) -> RulesSimulation | None:
        async with self._uow_factory() as uow:
            if not await uow.simulations.repository_visible(request.repository_id):
                return None
            now = self._now()
            await uow.simulations.expire_overdue(cutoff=now - SIMULATION_DEADLINE, now=now)
            for _ in range(_CREATE_ATTEMPTS):
                active = await uow.simulations.active_id()
                if active is not None:
                    raise ActiveRulesSimulationExists(active)
                budget = await uow.simulations.daily_budget(request.repository_id, now=now)
                if budget is None:
                    return None
                if daily_budget_paused(*budget):
                    raise RulesSimulationBudgetPaused
                windows = await uow.simulations.created_since(
                    request.repository_id, now - SIMULATION_RATE_WINDOW
                )
                retry_after = _retry_after(*windows, now=now)
                if retry_after is not None:
                    raise RulesSimulationRateLimited(retry_after)
                created = await uow.simulations.create(self._new_id(), request, created_at=now)
                if created is not None:
                    await uow.commit()
                    return created
        raise RuntimeError("the active rules simulation kept changing")


def _retry_after(
    by_user: SimulationWindow, by_repository: SimulationWindow, *, now: datetime
) -> int | None:
    """Seconds until the oldest simulation leaves each full window; ``None`` when neither is."""
    waits = [
        ceil((window.oldest + SIMULATION_RATE_WINDOW - now).total_seconds())
        for window, limit in (
            (by_user, MAX_SIMULATIONS_PER_USER),
            (by_repository, MAX_SIMULATIONS_PER_REPOSITORY),
        )
        if window.oldest is not None and window.count >= limit
    ]
    return max(waits, default=None)


class GetRulesSimulation:
    """Read a simulation of the caller; an overdue one is failed with ``deadline_exceeded``."""

    def __init__(
        self,
        uow_factory: Callable[[], RulesSimulationUnitOfWork],
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._uow_factory = uow_factory
        self._now = now

    async def execute(self, simulation_id: UUID) -> RulesSimulation | None:
        async with self._uow_factory() as uow:
            simulation = await uow.simulations.get(simulation_id)
            now = self._now()
            if (
                simulation is None
                or simulation.status not in ACTIVE_SIMULATION_STATUSES
                or simulation.created_at > now - SIMULATION_DEADLINE
            ):
                return simulation
            await uow.simulations.expire_overdue(cutoff=now - SIMULATION_DEADLINE, now=now)
            await uow.commit()
            return await uow.simulations.get(simulation_id)


def check_simulation_input(request: RulesSimulationRequest) -> None:
    """Refuse a path, code or rules the simulation cannot take (RULES_FORMAT_SPEC §3.3, §9)."""
    if not is_supported_path(request.path):
        raise RulesSimulationRejected("path_invalid")
    try:
        size = len(request.content.encode("utf-8"))
    except UnicodeEncodeError:
        raise RulesSimulationRejected("content_invalid") from None
    # PostgreSQL text cannot hold U+0000.
    if "\x00" in request.content:
        raise RulesSimulationRejected("content_invalid")
    if size > MAX_CONTENT_BYTES:
        raise RulesSimulationRejected("content_too_large", limit=MAX_CONTENT_BYTES, actual=size)
    if request.mode is RulesSimulationMode.DIFF:
        try:
            pasted_diff(request.repository_id, request.path, request.content)
        except UnifiedDiffError:
            raise RulesSimulationRejected("content_invalid") from None
    if not request.rules_md:
        return
    try:
        _check_rules(request.rules_md)
    except PolicyError as error:
        # ``from None``: the error text of a mask quotes it, and the rules stay unquoted.
        raise RulesSimulationRejected(
            "rules_invalid", diagnostics=(RulesInputDiagnostic.from_error(error),)
        ) from None


def _check_rules(rules_md: str) -> None:
    try:
        raw = rules_md.encode("utf-8")
    except UnicodeEncodeError:
        raise PolicyError(
            PolicyErrorCode.DOCUMENT_DECODE_ERROR,
            "The policy document must be valid UTF-8",
            source_path=RULES_DOCUMENT_PATH,
        ) from None
    document = normalize_document(RULES_DOCUMENT_PATH, raw, blob_oid=git_blob_oid(raw))
    parse_review_ignore(document.text)
    # The playground is detached from the repository: there is no AGENTS.md (#311 Scope).
    tokens = policy_document_tokens(
        document,
        missing_document(AGENTS_DOCUMENT_PATH),
        token_counter_for(SIMULATION_COUNTER_VERSION),
    )
    if tokens > DEFAULT_MAX_POLICY_TOKENS:
        raise PolicyError(
            PolicyErrorCode.PROMPT_BUDGET_EXCEEDED,
            "The rendered rules exceed the token budget of the policy documents",
            limit=DEFAULT_MAX_POLICY_TOKENS,
            actual=tokens,
        )
