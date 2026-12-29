"""Fakes of rules simulations (#311): the store of one caller, and the models of one review."""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Iterable
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Self
from uuid import UUID

import httpx

from app.modules.reviews.application.ast_symbols import (
    AstFacts,
    AstFailureReason,
    ParseRequest,
    SuggestionValidationRequest,
    SuggestionValidationResult,
)
from app.modules.reviews.application.execute_review import (
    PullRequestMetaSource,
    ReviewModel,
    ReviewReply,
)
from app.modules.reviews.application.llm import RunCallContext
from app.modules.reviews.application.prompt_builder import (
    DEFAULT_BACKEND_V1_CHECKSUM,
    PullRequestMeta,
    ReviewContext,
    ReviewRule,
    file_block_id,
)
from app.modules.reviews.application.reflection_pass import ReflectionPass, VerifierReply
from app.modules.reviews.application.review_rules_simulation import (
    SimulationPins,
    SimulationReview,
)
from app.modules.reviews.application.rules_simulation import (
    ACTIVE_SIMULATION_STATUSES,
    DEADLINE_EXCEEDED,
    RulesSimulation,
    RulesSimulationMode,
    RulesSimulationRequest,
    RulesSimulationStatus,
    SimulationContext,
    SimulationFinding,
    SimulationRequirement,
    SimulationRules,
    SimulationWindow,
)
from tests.llm_fakes import completion
from tests.policy_snapshot_fakes import make_complete_prompt_bindings

CALLER_ID = 42
VISIBLE_REPOSITORY_ID = UUID("00000000-0000-4000-8000-0000000000a2")


def _window(created: Iterable[datetime]) -> SimulationWindow:
    times = list(created)
    return SimulationWindow(len(times), min(times, default=None))


class FakeRulesSimulations:
    """Store and unit of work in one; a change is seen by others only after ``commit``.

    ``rows`` maps a simulation id to its owner's user id and the simulation.
    """

    def __init__(
        self,
        *,
        user_id: int = CALLER_ID,
        visible: frozenset[UUID] = frozenset({VISIBLE_REPOSITORY_ID}),
    ) -> None:
        self.user_id = user_id
        self.visible = visible
        self.rows: dict[UUID, tuple[int, RulesSimulation]] = {}
        self.entered = 0
        # The daily budget of the repositories' Workspace and its spend of the day.
        self.budget = (Decimal(0), Decimal(0))
        self._working: dict[UUID, tuple[int, RulesSimulation]] | None = None

    def for_user(self, user_id: int) -> FakeRulesSimulations:
        """Another caller over the same rows."""
        other = FakeRulesSimulations(user_id=user_id, visible=self.visible)
        other.rows = self.rows
        other.budget = self.budget
        return other

    @property
    def simulations(self) -> Self:
        return self

    @property
    def in_transaction(self) -> bool:
        return self._working is not None

    async def __aenter__(self) -> Self:
        self.entered += 1
        self._working = dict(self.rows)
        return self

    async def __aexit__(self, *args: object) -> None:
        self._working = None

    async def commit(self) -> None:
        self.rows.clear()
        self.rows.update(self._rows)

    async def rollback(self) -> None:
        self._working = dict(self.rows)

    @property
    def _rows(self) -> dict[UUID, tuple[int, RulesSimulation]]:
        assert self._working is not None, "the unit of work is not active"
        return self._working

    async def repository_visible(self, repository_id: UUID) -> bool:
        return repository_id in self.visible

    async def daily_budget(
        self, repository_id: UUID, *, now: datetime
    ) -> tuple[Decimal, Decimal] | None:
        return self.budget if repository_id in self.visible else None

    async def created_since(
        self, repository_id: UUID, since: datetime
    ) -> tuple[SimulationWindow, SimulationWindow]:
        recent = [(owner, item) for owner, item in self._rows.values() if item.created_at > since]
        return (
            _window(item.created_at for owner, item in recent if owner == self.user_id),
            _window(item.created_at for _, item in recent if item.repository_id == repository_id),
        )

    async def expire_overdue(self, *, cutoff: datetime, now: datetime) -> None:
        for simulation_id, (owner, item) in list(self._rows.items()):
            if (
                owner == self.user_id
                and item.status in ACTIVE_SIMULATION_STATUSES
                and item.created_at <= cutoff
            ):
                self._rows[simulation_id] = (
                    owner,
                    dataclasses.replace(
                        item,
                        status=RulesSimulationStatus.FAILED,
                        error_code=DEADLINE_EXCEEDED,
                        finished_at=now,
                    ),
                )

    async def create(
        self, simulation_id: UUID, request: RulesSimulationRequest, *, created_at: datetime
    ) -> RulesSimulation | None:
        if await self.active_id() is not None:
            return None
        simulation = RulesSimulation(
            id=simulation_id,
            repository_id=request.repository_id,
            mode=request.mode,
            path=request.path,
            status=RulesSimulationStatus.QUEUED,
            error_code=None,
            created_at=created_at,
            finished_at=None,
        )
        self._rows[simulation_id] = (self.user_id, simulation)
        return simulation

    async def fail_queued(self, simulation_id: UUID, error_code: str, *, now: datetime) -> None:
        owner, item = self._rows[simulation_id]
        if item.status is RulesSimulationStatus.QUEUED:
            self._rows[simulation_id] = (
                owner,
                dataclasses.replace(
                    item,
                    status=RulesSimulationStatus.FAILED,
                    error_code=error_code,
                    finished_at=now,
                ),
            )

    async def active_id(self) -> UUID | None:
        return next(
            (
                item.id
                for owner, item in self._rows.values()
                if owner == self.user_id and item.status in ACTIVE_SIMULATION_STATUSES
            ),
            None,
        )

    async def get(self, simulation_id: UUID) -> RulesSimulation | None:
        row = self._rows.get(simulation_id)
        if row is None or row[0] != self.user_id or row[1].repository_id not in self.visible:
            return None
        return row[1]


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


@dataclass(frozen=True)
class SimulationJob:
    simulation: RulesSimulation
    request: RulesSimulationRequest


class FakeSimulationJobs:
    """The worker's store and unit of work over one simulation; kept only after ``commit``."""

    def __init__(self, job: SimulationJob) -> None:
        self.job = job
        self.in_transaction = False
        # Raised by the write of a result, or by every write of an outcome.
        self.refuse_result: Exception | None = None
        self.refuse_writes: Exception | None = None
        self._working = job

    @property
    def simulations(self) -> Self:
        return self

    async def __aenter__(self) -> Self:
        assert not self.in_transaction
        self.in_transaction, self._working = True, self.job
        return self

    async def __aexit__(self, *args: object) -> None:
        self.in_transaction = False

    async def commit(self) -> None:
        self.job = self._working

    async def rollback(self) -> None:
        self._working = self.job

    def _move(
        self, simulation_id: UUID, start: RulesSimulationStatus, **changes: Any
    ) -> SimulationJob | None:
        current = self._working.simulation
        if current.id != simulation_id or current.status is not start:
            return None
        self._working = dataclasses.replace(
            self._working, simulation=dataclasses.replace(current, **changes)
        )
        return self._working

    async def claim(
        self, simulation_id: UUID
    ) -> tuple[RulesSimulation, RulesSimulationRequest] | None:
        job = self._move(
            simulation_id, RulesSimulationStatus.QUEUED, status=RulesSimulationStatus.RUNNING
        )
        return None if job is None else (job.simulation, job.request)

    async def succeed(
        self,
        simulation_id: UUID,
        review: SimulationReview,
        *,
        now: datetime,
    ) -> bool:
        for refusal in (self.refuse_result, self.refuse_writes):
            if refusal is not None:
                raise refusal
        job = self._move(
            simulation_id,
            RulesSimulationStatus.RUNNING,
            status=RulesSimulationStatus.SUCCEEDED,
            findings=review.findings,
            stop_reason=review.stop_reason,
            context=review.context,
            finished_at=now,
        )
        return job is not None

    async def fail(self, simulation_id: UUID, error_code: str, *, now: datetime) -> bool:
        if self.refuse_writes is not None:
            raise self.refuse_writes
        job = self._move(
            simulation_id,
            RulesSimulationStatus.RUNNING,
            status=RulesSimulationStatus.FAILED,
            error_code=error_code,
            finished_at=now,
        )
        return job is not None


PASTED_PATH = "app/service.py"
# What a new run of the repository would pin: the pinned backend defaults and prompt v10.
SIMULATION_PINS = SimulationPins(
    workspace_id=UUID(int=0xA),
    provider="github",
    system="SYSTEM PROMPT",
    rules=(ReviewRule("Error Handling Standards", ("app/**/*.py",), (), ("a", "b", "c", "d")),),
    service_defaults_rule_version_id=UUID(int=0xB),
    defaults_checksum=DEFAULT_BACKEND_V1_CHECKSUM,
    prompt_bindings=dataclasses.replace(
        make_complete_prompt_bindings(), review_system_version="v10"
    ),
)


def running_simulation() -> RulesSimulation:
    return RulesSimulation(
        id=UUID(int=0x311),
        repository_id=VISIBLE_REPOSITORY_ID,
        mode=RulesSimulationMode.CODE,
        path=PASTED_PATH,
        status=RulesSimulationStatus.RUNNING,
        error_code=None,
        created_at=datetime(2026, 12, 26, 12, 0, tzinfo=UTC),
        finished_at=None,
    )


def pasted(
    content: str,
    *,
    mode: RulesSimulationMode = RulesSimulationMode.CODE,
    path: str = PASTED_PATH,
    rules_md: str = "",
) -> RulesSimulationRequest:
    return RulesSimulationRequest(VISIBLE_REPOSITORY_ID, mode, path, content, rules_md)


# What ``pasted_finding(4, start_line=2, ...)`` becomes once the verifier supported it.
STORED_FINDING = SimulationFinding(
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
    verification="supported",
    requirement_refs=(SimulationRequirement(3, 3, check_id=None),),
)


STORED_CONTEXT = SimulationContext(
    language="Python",
    tokens=1240,
    symbols=("load_total",),
    imports=("sqlite3", "app.db"),
    rules=(
        SimulationRules(".review/rules.md", "a" * 64),
        SimulationRules("service-defaults", "b" * 64),
    ),
)


def pasted_finding(line: int, **changes: Any) -> dict[str, Any]:
    """A review answer on the pasted file that cites the lines it is about."""
    finding: dict[str, Any] = {
        "path": PASTED_PATH,
        "line": line,
        "start_line": None,
        "severity": "high",
        "category": "security",
        "title": f"Problem on line {line}",
        "body": "The environment is printed.",
        "suggestion": None,
        "confidence": 0.9,
        "rule_name": None,
        **changes,
    }
    first = finding["start_line"] or line
    evidence = {"block_id": file_block_id(PASTED_PATH), "start_line": first, "end_line": line}
    return {**finding, "evidence_refs": [evidence]}


@dataclass
class FakeSimulationModels:
    """The two models of one simulation: a scripted review and a verifier that supports it.

    The verifier contradicts the candidates whose title is in ``contradicted`` and cites, for a
    finding with a rule, the shown line of that rule.
    """

    answer: list[dict[str, Any]] | Exception
    contradicted: AbstractSet[str] = frozenset()
    reason: str = "Shown in the paste."
    contexts: list[ReviewContext] = field(default_factory=list)
    verifier_prompts: list[str] = field(default_factory=list)
    urls: list[httpx.URL] = field(default_factory=list)

    def __call__(
        self, context: RunCallContext, meta: PullRequestMetaSource
    ) -> tuple[ReviewModel, ReflectionPass]:
        self._meta = meta
        return self, ReflectionPass(self)

    async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta | None:
        return await self._meta.get_pull_request_meta(run_id)

    async def draft_review(self, *, context: ReviewContext) -> dict[str, Any] | ReviewReply:
        self.contexts.append(context)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self._review()

    def _review(self) -> dict[str, Any]:
        summary = {"problem": "One problem.", "done_well": "Small.", "effort": "small"}
        return {"findings": self.answer, "summary": summary}

    async def verify(self, *, system_prompt: str, user_prompt: str, **_: object) -> VerifierReply:
        return VerifierReply(output=self._verify(user_prompt))

    def handle(self, request: httpx.Request) -> httpx.Response:
        """The same two models behind the provider's HTTP API."""
        self.urls.append(request.url)
        body = json.loads(request.content)
        if body["response_format"]["json_schema"]["name"] == "VerificationOutput":
            return completion(json.dumps(self._verify(body["messages"][1]["content"])))
        return completion(json.dumps(self._review()))

    def _verify(self, user_prompt: str) -> dict[str, Any]:
        self.verifier_prompts.append(user_prompt)
        candidates = re.findall(
            r'<candidate candidate_id="([^"]+)" ([^>]*)>\n(.*?)</candidate>',
            user_prompt,
            flags=re.DOTALL,
        )
        # The rule of a rules file is its last line with text, numbered as the prompt has it.
        rules = re.findall(r"<repository_rules .*?</repository_rules>", user_prompt, re.DOTALL)
        rule_lines = re.findall(r'<line n="(\d+)">.+</line>', "".join(rules))
        rule_line = int(rule_lines[-1]) if rule_lines else 1
        return {"decisions": [self._decide(rule_line, *item) for item in candidates]}

    def _decide(self, rule_line: int, candidate_id: str, anchor: str, text: str) -> dict[str, Any]:
        [line] = re.findall(r'\bline="(\d+)"', anchor)
        [title] = re.findall(r"<title>(.*)</title>", text)
        evidence = {"block_id": file_block_id(PASTED_PATH), "start_line": int(line)}
        evidence["end_line"] = evidence["start_line"]
        requirement = None
        if ".review/rules.md" in text:
            requirement = {"block_id": "policy-rules", "check_id": None, "start_line": rule_line}
        elif "service-defaults:E1" in text:
            requirement = {"block_id": "service-defaults", "check_id": "E1", "start_line": 1}
        return {
            "candidate_id": candidate_id,
            "status": "contradicted" if title in self.contradicted else "supported",
            "reason": self.reason,
            "evidence_refs": [evidence],
            "requirement_refs": []
            if requirement is None
            else [{**requirement, "end_line": requirement["start_line"]}],
        }


@dataclass
class RecordingSuggestionParser:
    """A parser that gives every suggestion ``result`` and every file ``facts``; it records what
    it was sent."""

    result: SuggestionValidationResult = SuggestionValidationResult(is_valid=True)
    facts: AstFacts | AstFailureReason | Exception = AstFailureReason.AST_FAILED
    requests: list[SuggestionValidationRequest] = field(default_factory=list)
    closed: bool = False

    async def validate_suggestions(
        self, requests: tuple[SuggestionValidationRequest, ...]
    ) -> dict[str, SuggestionValidationResult]:
        self.requests.extend(requests)
        return {request.key: self.result for request in requests}

    async def parse_many(
        self, requests: tuple[ParseRequest, ...]
    ) -> dict[str, AstFacts | AstFailureReason]:
        if isinstance(self.facts, Exception):
            raise self.facts
        return {request.key: self.facts for request in requests}

    async def aclose(self) -> None:
        self.closed = True
