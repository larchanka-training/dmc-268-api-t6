"""One webhook Run per PR/head, post-commit publish, and durable cancellation."""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from types import TracebackType
from typing import Self
from uuid import UUID, uuid4

import psycopg
import pytest
from alembic.config import Config
from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.schema import CreateSchema, DropSchema

from alembic import command
from app.common.infrastructure.db.enums import CodeChangeState, Engine, RunState, WaitForCi
from app.modules.repositories.infrastructure.models import Repository
from app.modules.reviews.application.determine_ci_eligibility import (
    CiEligibility,
    CiProviderCheckpoint,
    CiSnapshot,
    CiWaitMode,
    DetermineCiEligibility,
    EligibilityCandidate,
    EligibilityReason,
    WebhookRunIdentity,
)
from app.modules.reviews.application.project_github_pull_request import (
    ProjectGitHubPullRequest,
    PullRequestEvent,
    PullRequestLabelEvent,
    PullRequestState,
)
from app.modules.reviews.application.sweep_no_ci import DueNoCiCandidate, SweepNoCi
from app.modules.reviews.application.trigger_from_delivery import (
    CiTriggerEvent,
    ProjectedPullRequestTarget,
    RunTriggerOutcome,
    TriggerFromDelivery,
)
from app.modules.reviews.application.try_enqueue_webhook_run import (
    UNSET,
    CandidateMiss,
    DuplicateReason,
    EnqueueResult,
    EnqueueStatus,
    PendingRunMessage,
    RunInsertCandidate,
    RunPublicationKind,
    TryEnqueueWebhookRun,
    UnsetType,
)
from app.modules.reviews.infrastructure.ci_eligibility_candidates import (
    SqlAlchemyEligibilityCandidateStore,
)
from app.modules.reviews.infrastructure.github_pull_request_projection import (
    SqlAlchemyPullRequestProjectionUnitOfWork,
)
from app.modules.reviews.infrastructure.models import CodeChange, Run
from app.modules.reviews.infrastructure.no_ci_sweep_candidates import (
    SqlAlchemySweepNoCiUnitOfWork,
)
from app.modules.reviews.infrastructure.webhook_run_targets import (
    SqlAlchemyRunTriggerUnitOfWork,
)
from app.modules.reviews.infrastructure.webhook_runs import SqlAlchemyWebhookRunUnitOfWork
from tests.trigger_uow import candidates_uow, targets_uow

_PR = UUID("11111111-1111-1111-1111-111111111111")
_RUN = UUID("22222222-2222-2222-2222-222222222222")
_REPO = UUID("33333333-3333-3333-3333-333333333333")
_WS = UUID("44444444-4444-4444-4444-444444444444")
_RULE = UUID("55555555-5555-5555-5555-555555555555")
_PROMPT = UUID("66666666-6666-6666-6666-666666666666")
_INSTALLATION = UUID("77777777-7777-7777-7777-777777777777")
_HEAD = "a" * 40
_BASE = "b" * 40
_NOW = datetime(2026, 9, 28, 12, 0, tzinfo=UTC)


def _ci_candidate() -> EligibilityCandidate:
    return EligibilityCandidate(
        _PR,
        17,
        "octo/repo",
        _HEAD,
        PullRequestState.OPEN,
        True,
        True,
        _NOW,
        _NOW,
        CiWaitMode.ALWAYS,
        identity=WebhookRunIdentity("github", _INSTALLATION, _WS, _REPO, 101),
    )


def _insert_candidate() -> RunInsertCandidate:
    return RunInsertCandidate(
        ci=_ci_candidate(),
        origin_provider_installation_id=_INSTALLATION,
        repository_id=_REPO,
        workspace_id=_WS,
        repository_external_id=101,
        pr_number=7,
        base_sha=_BASE,
        base_ref="main",
        engine="fast",
        rule_version_id=_RULE,
        prompt_version_id=_PROMPT,
        severity_threshold="all",
        max_comments=10,
        conventions_prompt_version_id=None,
        verifier_prompt_version_id=None,
    )


@dataclass
class Eligibility:
    calls: int = 0
    decision: CiEligibility = field(
        default_factory=lambda: CiEligibility(
            True, EligibilityReason.ELIGIBLE, _HEAD, _ci_candidate()
        )
    )

    async def execute(
        self,
        code_change_id: UUID,
        expected_head_sha: str,
        *,
        expected_installation_external_id: int | None = None,
    ) -> CiEligibility:
        self.calls += 1
        return self.decision


@dataclass
class Runs:
    candidate: RunInsertCandidate | CandidateMiss = field(default_factory=_insert_candidate)
    pending: PendingRunMessage | None = None
    duplicate: DuplicateReason = DuplicateReason.ACTIVE_RUN
    published: bool = False
    notifications: list[tuple[UUID, UUID, str]] = field(default_factory=list)
    actors: list[str | None | UnsetType] = field(default_factory=list)

    async def lock_candidate(self, code_change_id: UUID) -> RunInsertCandidate | CandidateMiss:
        return self.candidate

    async def insert_webhook_run(
        self,
        candidate: RunInsertCandidate,
        now: datetime,
        *,
        triggered_by: str | None | UnsetType = UNSET,
    ) -> PendingRunMessage | DuplicateReason:
        self.actors.append(triggered_by)
        if self.pending is not None:
            return self.duplicate
        self.pending = PendingRunMessage.from_candidate(_RUN, candidate, now)
        return self.pending

    async def mark_published(self, run_id: UUID, now: datetime) -> None:
        assert run_id == _RUN
        self.published = True

    async def notify_run_updated(self, run_id: UUID, workspace_id: UUID, status: str) -> None:
        self.notifications.append((run_id, workspace_id, status))

    async def pending_messages(self, limit: int) -> tuple[PendingRunMessage, ...]:
        return (self.pending,) if self.pending is not None and not self.published else ()


@dataclass
class Uow:
    store: Runs = field(default_factory=Runs)
    active: bool = False
    commits: int = 0

    @property
    def runs(self) -> Runs:
        return self.store

    async def __aenter__(self) -> Self:
        self.active = True
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.active = False

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        pass


@dataclass
class Publisher:
    uow: Uow
    fail: bool = False
    messages: list[PendingRunMessage] = field(default_factory=list)

    async def publish_confirmed(
        self, message: PendingRunMessage, *, kind: RunPublicationKind = RunPublicationKind.QUEUED
    ) -> None:
        assert kind is RunPublicationKind.QUEUED
        assert self.uow.active is False
        self.messages.append(message)
        if self.fail:
            raise RuntimeError("publisher confirm unavailable")


def test_enqueue_pins_run_message_and_publishes_only_after_commit() -> None:
    uow = Uow()
    publisher = Publisher(uow)
    use_case = TryEnqueueWebhookRun(
        eligibility=Eligibility(), uow_factory=lambda: uow, publisher=publisher, now=lambda: _NOW
    )

    result = asyncio.run(use_case.execute(_PR, _HEAD))

    assert result.status == EnqueueStatus.ENQUEUED
    assert result.run_id == _RUN
    assert result.reason is None
    assert uow.commits == 2
    assert uow.store.published is True
    assert uow.store.notifications == [(_RUN, _WS, "queued")]
    assert publisher.messages[0].run_id == _RUN
    assert publisher.messages[0].attempt == 1
    assert publisher.messages[0].head_sha == _HEAD
    assert publisher.messages[0].base_sha == _BASE
    assert publisher.messages[0].rule_version_id == _RULE
    assert publisher.messages[0].prompt_version_id == _PROMPT


def test_publication_pointer_contains_typed_run_data_without_wire_encoding() -> None:
    message = PendingRunMessage.from_candidate(_RUN, _insert_candidate(), _NOW)

    assert message.run_id == _RUN
    assert message.workspace_id == _WS
    assert message.repository_id == _REPO
    assert message.requested_at == _NOW
    assert not hasattr(message, "as_payload")
    assert not hasattr(message, "schema")
    assert not hasattr(message, "message_id")
    assert not hasattr(message, "trigger")


def test_failed_publish_remains_replayable_and_duplicate_does_not_create_second_run() -> None:
    uow = Uow()
    publisher = Publisher(uow, fail=True)
    use_case = TryEnqueueWebhookRun(
        eligibility=Eligibility(), uow_factory=lambda: uow, publisher=publisher, now=lambda: _NOW
    )

    first = asyncio.run(use_case.execute(_PR, _HEAD))
    duplicate = asyncio.run(use_case.execute(_PR, _HEAD))

    assert first.status == EnqueueStatus.PUBLICATION_PENDING
    assert duplicate.status == EnqueueStatus.DUPLICATE
    assert uow.store.published is False
    publisher.fail = False
    replayed = asyncio.run(use_case.replay_pending_publications())
    assert replayed == 1
    assert uow.store.published is True
    assert [message.run_id for message in publisher.messages] == [_RUN, _RUN]


def _enqueue(
    *, eligibility: Eligibility | None = None, store: Runs | None = None
) -> tuple[TryEnqueueWebhookRun, Uow]:
    uow = Uow(store=store if store is not None else Runs())
    use_case = TryEnqueueWebhookRun(
        eligibility=eligibility if eligibility is not None else Eligibility(),
        uow_factory=lambda: uow,
        publisher=Publisher(uow),
        now=lambda: _NOW,
    )
    return use_case, uow


@pytest.mark.parametrize(
    ("gate", "reason"),
    [
        (EligibilityReason.UNKNOWN_PR, "unknown_pr"),
        (EligibilityReason.DISABLED_REPOSITORY, "disabled_repository"),
        (EligibilityReason.CLOSED_PR, "closed_pr"),
        (EligibilityReason.LABEL_NOT_ACTIVE, "label_not_active"),
        (EligibilityReason.STALE_HEAD, "stale_head"),
        (EligibilityReason.STALE_STATE, "stale_state"),
        (EligibilityReason.WAITING_FOR_CI, "waiting_for_ci"),
        (EligibilityReason.CI_BLOCKED, "ci_blocked"),
    ],
)
def test_an_ineligible_decision_reports_the_gate_reason(
    gate: EligibilityReason, reason: str
) -> None:
    decision = CiEligibility(False, gate, _HEAD)
    use_case, uow = _enqueue(eligibility=Eligibility(decision=decision))

    result = asyncio.run(use_case.execute(_PR, _HEAD))

    assert result == EnqueueResult(EnqueueStatus.INELIGIBLE, reason=reason)
    assert uow.commits == 0


def test_an_ineligible_decision_carries_what_blocks_or_delays_the_gate() -> None:
    decision = CiEligibility(
        False, EligibilityReason.CI_BLOCKED, _HEAD, detail="check suite app=5111174 queued"
    )
    use_case, uow = _enqueue(eligibility=Eligibility(decision=decision))

    result = asyncio.run(use_case.execute(_PR, _HEAD))

    assert result == EnqueueResult(
        EnqueueStatus.INELIGIBLE, reason="ci_blocked", detail="check suite app=5111174 queued"
    )
    assert uow.commits == 0


@pytest.mark.parametrize(
    ("miss", "status", "reason"),
    [
        (CandidateMiss.MISSING_INSTALLATION, EnqueueStatus.UNCONFIGURED, "missing_installation"),
        (CandidateMiss.MISSING_RULES, EnqueueStatus.UNCONFIGURED, "missing_rules"),
        (CandidateMiss.MISSING_PROMPT, EnqueueStatus.UNCONFIGURED, "missing_prompt"),
        (CandidateMiss.PULL_REQUEST_GONE, EnqueueStatus.STALE, "pull_request_gone"),
        (CandidateMiss.REPOSITORY_GONE, EnqueueStatus.STALE, "repository_gone"),
    ],
)
def test_a_missing_candidate_names_what_is_missing(
    miss: CandidateMiss, status: EnqueueStatus, reason: str
) -> None:
    use_case, uow = _enqueue(store=Runs(candidate=miss))

    result = asyncio.run(use_case.execute(_PR, _HEAD))

    assert result == EnqueueResult(status, reason=reason)
    assert uow.commits == 0
    assert uow.store.pending is None


def test_a_candidate_that_moved_since_the_decision_is_stale_with_state_changed() -> None:
    moved = replace(_insert_candidate(), ci=replace(_ci_candidate(), head_sha="c" * 40))
    use_case, uow = _enqueue(store=Runs(candidate=moved))

    result = asyncio.run(use_case.execute(_PR, _HEAD))

    assert result == EnqueueResult(EnqueueStatus.STALE, reason="state_changed")
    assert uow.store.pending is None


@pytest.mark.parametrize(
    ("duplicate", "reason"),
    [
        (DuplicateReason.ACTIVE_RUN, "active_run"),
        (DuplicateReason.HEAD_ALREADY_REVIEWED, "head_already_reviewed"),
    ],
)
def test_a_duplicate_reports_why_no_second_run_was_created(
    duplicate: DuplicateReason, reason: str
) -> None:
    pending = PendingRunMessage.from_candidate(_RUN, _insert_candidate(), _NOW)
    use_case, uow = _enqueue(store=Runs(pending=pending, duplicate=duplicate))

    result = asyncio.run(use_case.execute(_PR, _HEAD))

    assert result == EnqueueResult(EnqueueStatus.DUPLICATE, reason=reason)
    assert uow.commits == 0


def test_repeated_ci_delivery_routes_to_one_run() -> None:
    @dataclass
    class Targets:
        async def for_pr(self, event: PullRequestEvent) -> ProjectedPullRequestTarget:
            return ProjectedPullRequestTarget(_PR, _HEAD)

        async def for_ci(self, event: CiTriggerEvent) -> tuple[UUID, ...]:
            assert event == CiTriggerEvent(17, 101, _HEAD)
            return (_PR,)

    uow = Uow()
    publisher = Publisher(uow)
    trigger = TriggerFromDelivery(
        uow_factory=targets_uow(Targets()),
        enqueuer=TryEnqueueWebhookRun(
            eligibility=Eligibility(),
            uow_factory=lambda: uow,
            publisher=publisher,
            now=lambda: _NOW,
        ),
    )

    asyncio.run(trigger.on_ci(CiTriggerEvent(17, 101, _HEAD)))
    asyncio.run(trigger.on_ci(CiTriggerEvent(17, 101, _HEAD)))

    assert uow.commits == 2
    assert [message.run_id for message in publisher.messages] == [_RUN]


def test_ci_delivery_commits_unit_of_work_before_enqueue() -> None:
    @dataclass
    class Targets:
        async def for_pr(self, event: PullRequestEvent) -> ProjectedPullRequestTarget | None:
            return None

        async def for_ci(self, event: CiTriggerEvent) -> tuple[UUID, ...]:
            return (_PR,)

    @dataclass
    class FakeTriggerUow:
        targets: Targets = field(default_factory=Targets)
        committed: bool = False

        async def __aenter__(self) -> FakeTriggerUow:
            return self

        async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
            pass

        async def commit(self) -> None:
            self.committed = True

        async def rollback(self) -> None:
            pass

    enqueued: list[tuple[UUID, str]] = []

    class FakeEnqueuer:
        def __init__(self, trigger_uow: FakeTriggerUow) -> None:
            self._trigger_uow = trigger_uow

        async def execute(
            self,
            code_change_id: UUID,
            expected_head_sha: str,
            *,
            expected_installation_external_id: int | None = None,
            triggered_by: str | None | UnsetType = UNSET,
        ) -> EnqueueResult:
            assert self._trigger_uow.committed is True
            enqueued.append((code_change_id, expected_head_sha))
            return EnqueueResult(EnqueueStatus.ENQUEUED)

    fake_uow = FakeTriggerUow()
    trigger = TriggerFromDelivery(
        uow_factory=lambda: fake_uow,
        enqueuer=FakeEnqueuer(fake_uow),
    )

    asyncio.run(trigger.on_ci(CiTriggerEvent(17, 101, _HEAD, "check_suite")))

    assert fake_uow.committed is True
    assert enqueued == [(_PR, _HEAD)]


def test_delayed_label_enqueues_projected_head_instead_of_webhook_head() -> None:
    current_head = "c" * 40
    observed: list[tuple[UUID, str]] = []

    class Targets:
        async def for_pr(self, event: PullRequestEvent) -> ProjectedPullRequestTarget:
            assert event.head_sha == _HEAD
            return ProjectedPullRequestTarget(_PR, current_head)

        async def for_ci(self, event: CiTriggerEvent) -> tuple[UUID, ...]:
            return ()

    class Enqueuer:
        async def execute(
            self,
            code_change_id: UUID,
            expected_head_sha: str,
            *,
            expected_installation_external_id: int | None = None,
            triggered_by: str | None | UnsetType = UNSET,
        ) -> EnqueueResult:
            observed.append((code_change_id, expected_head_sha))
            return EnqueueResult(EnqueueStatus.ENQUEUED)

    event = PullRequestEvent(
        action="labeled",
        installation_external_id=17,
        repository_external_id=101,
        external_id=901,
        number=7,
        title="Review parser",
        description=None,
        author_login="alice",
        web_url="https://github.com/octo/repo/pull/7",
        source_branch="feature",
        target_branch="main",
        base_sha=_BASE,
        head_sha=_HEAD,
        state=PullRequestState.OPEN,
        provider_updated_at=_NOW,
    )

    asyncio.run(
        TriggerFromDelivery(uow_factory=targets_uow(Targets()), enqueuer=Enqueuer()).on_label(
            PullRequestLabelEvent(event, "ai-review")
        )
    )

    assert observed == [(_PR, current_head)]


def _outcome_event(action: str = "labeled") -> PullRequestEvent:
    return PullRequestEvent(
        action=action,
        installation_external_id=17,
        repository_external_id=101,
        external_id=901,
        number=7,
        title="Review parser",
        description=None,
        author_login="alice",
        web_url="https://github.com/octo/repo/pull/7",
        source_branch="feature",
        target_branch="main",
        base_sha=_BASE,
        head_sha=_HEAD,
        state=PullRequestState.OPEN,
        provider_updated_at=_NOW,
    )


@dataclass
class OutcomeTargets:
    pull_request: ProjectedPullRequestTarget | None = ProjectedPullRequestTarget(_PR, _HEAD)
    ci: tuple[UUID, ...] = (_PR,)

    async def for_pr(self, event: PullRequestEvent) -> ProjectedPullRequestTarget | None:
        return self.pull_request

    async def for_ci(self, event: CiTriggerEvent) -> tuple[UUID, ...]:
        return self.ci


@dataclass
class OutcomeEnqueuer:
    results: list[EnqueueResult]
    calls: list[tuple[UUID, str]] = field(default_factory=list)

    async def execute(
        self,
        code_change_id: UUID,
        expected_head_sha: str,
        *,
        expected_installation_external_id: int | None = None,
        triggered_by: str | None | UnsetType = UNSET,
    ) -> EnqueueResult:
        self.calls.append((code_change_id, expected_head_sha))
        return self.results.pop(0)


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (
            EnqueueResult(EnqueueStatus.ENQUEUED, _RUN),
            f"pr={_PR} head=aaaaaaa: enqueued run={_RUN}",
        ),
        (
            EnqueueResult(EnqueueStatus.PUBLICATION_PENDING, _RUN),
            f"pr={_PR} head=aaaaaaa: publication_pending run={_RUN}",
        ),
        (
            EnqueueResult(EnqueueStatus.INELIGIBLE, reason="ci_blocked"),
            f"pr={_PR} head=aaaaaaa: ineligible (ci_blocked)",
        ),
        (
            EnqueueResult(EnqueueStatus.UNCONFIGURED, reason="missing_rules"),
            f"pr={_PR} head=aaaaaaa: unconfigured (missing_rules)",
        ),
        (
            EnqueueResult(EnqueueStatus.STALE, reason="state_changed"),
            f"pr={_PR} head=aaaaaaa: stale (state_changed)",
        ),
        (
            EnqueueResult(EnqueueStatus.DUPLICATE, reason="active_run"),
            f"pr={_PR} head=aaaaaaa: duplicate (active_run)",
        ),
    ],
)
def test_pr_and_label_triggers_report_the_enqueue_outcome(
    result: EnqueueResult, expected: str
) -> None:
    enqueuer = OutcomeEnqueuer([result, result])
    trigger = TriggerFromDelivery(uow_factory=targets_uow(OutcomeTargets()), enqueuer=enqueuer)

    assert asyncio.run(trigger.on_pr(_outcome_event("synchronize"))) == RunTriggerOutcome(expected)
    assert asyncio.run(
        trigger.on_label(PullRequestLabelEvent(_outcome_event(), "ai-review"))
    ) == RunTriggerOutcome(expected)
    assert enqueuer.calls == [(_PR, _HEAD), (_PR, _HEAD)]


def test_a_run_whose_publish_failed_is_reported_as_publication_pending_with_its_run() -> None:
    uow = Uow()
    trigger = TriggerFromDelivery(
        uow_factory=targets_uow(OutcomeTargets()),
        enqueuer=TryEnqueueWebhookRun(
            eligibility=Eligibility(),
            uow_factory=lambda: uow,
            publisher=Publisher(uow, fail=True),
            now=lambda: _NOW,
        ),
    )

    outcome = asyncio.run(trigger.on_pr(_outcome_event("synchronize")))

    assert outcome == RunTriggerOutcome(f"pr={_PR} head=aaaaaaa: publication_pending run={_RUN}")


def test_a_pr_with_no_open_row_is_reported_without_enqueueing() -> None:
    enqueuer = OutcomeEnqueuer([])
    trigger = TriggerFromDelivery(
        uow_factory=targets_uow(OutcomeTargets(pull_request=None)), enqueuer=enqueuer
    )

    assert asyncio.run(trigger.on_pr(_outcome_event("reopened"))) == RunTriggerOutcome(
        "no open pull request"
    )
    assert asyncio.run(
        trigger.on_label(PullRequestLabelEvent(_outcome_event(), "ai-review"))
    ) == RunTriggerOutcome("no open pull request")
    assert enqueuer.calls == []


def test_qualifying_delivery_passes_the_sender_and_ci_does_not() -> None:
    recorded: list[str | None | UnsetType] = []

    class Enqueuer:
        async def execute(
            self,
            code_change_id: UUID,
            expected_head_sha: str,
            *,
            expected_installation_external_id: int | None = None,
            triggered_by: str | None | UnsetType = UNSET,
        ) -> EnqueueResult:
            recorded.append(triggered_by)
            return EnqueueResult(EnqueueStatus.ENQUEUED)

    trigger = TriggerFromDelivery(uow_factory=targets_uow(OutcomeTargets()), enqueuer=Enqueuer())

    asyncio.run(trigger.on_pr(replace(_outcome_event("synchronize"), sender_login="octocat")))
    asyncio.run(trigger.on_pr(replace(_outcome_event("reopened"), sender_login="dependabot[bot]")))
    asyncio.run(
        trigger.on_label(
            PullRequestLabelEvent(
                replace(_outcome_event("labeled"), sender_login="labeler"), "ai-review"
            )
        )
    )
    asyncio.run(trigger.on_pr(replace(_outcome_event("synchronize"), sender_login=None)))
    asyncio.run(trigger.on_ci(CiTriggerEvent(17, 101, _HEAD, "check_suite")))

    assert recorded == ["octocat", "dependabot[bot]", "labeler", None, UNSET]


def test_pr_trigger_ignores_sender_for_stale_head_event() -> None:
    stale_head = "f" * 40
    recorded: list[tuple[str, str | None | UnsetType]] = []

    class Enqueuer:
        async def execute(
            self,
            code_change_id: UUID,
            expected_head_sha: str,
            *,
            expected_installation_external_id: int | None = None,
            triggered_by: str | None | UnsetType = UNSET,
        ) -> EnqueueResult:
            recorded.append(("execute", triggered_by))
            return EnqueueResult(EnqueueStatus.ENQUEUED)

        async def reenter_skipped(
            self,
            code_change_id: UUID,
            expected_head_sha: str,
            *,
            expected_installation_external_id: int,
            triggered_by: str | None | UnsetType = UNSET,
        ) -> EnqueueResult | None:
            recorded.append(("reenter", triggered_by))
            return None

    trigger = TriggerFromDelivery(uow_factory=targets_uow(OutcomeTargets()), enqueuer=Enqueuer())

    asyncio.run(
        trigger.on_pr(
            replace(_outcome_event("reopened"), head_sha=stale_head, sender_login="old-author")
        )
    )
    asyncio.run(
        trigger.on_pr_edited(
            replace(_outcome_event("edited"), head_sha=stale_head, sender_login="old-editor")
        )
    )
    asyncio.run(
        trigger.on_pr(
            replace(_outcome_event("synchronize"), head_sha=_HEAD, sender_login="current-author")
        )
    )

    assert recorded == [
        ("reenter", None),
        ("execute", UNSET),
        ("reenter", None),
        ("execute", "current-author"),
    ]


def test_delivery_forwards_the_named_actor_into_the_run_store() -> None:
    class Targets:
        async def for_pr(self, event: PullRequestEvent) -> ProjectedPullRequestTarget:
            return ProjectedPullRequestTarget(_PR, _HEAD)

        async def for_ci(self, event: CiTriggerEvent) -> tuple[UUID, ...]:
            return (_PR,)

    store = Runs()
    enqueue = TryEnqueueWebhookRun(
        eligibility=Eligibility(),
        uow_factory=lambda: Uow(store=store),
        publisher=Publisher(Uow(store=store)),
        now=lambda: _NOW,
    )
    trigger = TriggerFromDelivery(uow_factory=targets_uow(Targets()), enqueuer=enqueue)

    asyncio.run(trigger.on_pr(replace(_outcome_event("synchronize"), sender_login="octocat")))
    store.pending = None
    asyncio.run(trigger.on_pr(replace(_outcome_event("reopened"), sender_login="dependabot[bot]")))
    store.pending = None
    asyncio.run(
        trigger.on_label(
            PullRequestLabelEvent(
                replace(_outcome_event("labeled"), sender_login="labeler"), "ai-review"
            )
        )
    )
    store.pending = None
    asyncio.run(trigger.on_pr(replace(_outcome_event("synchronize"), sender_login=None)))
    store.pending = None
    asyncio.run(trigger.on_ci(CiTriggerEvent(17, 101, _HEAD, "check_suite")))
    store.pending = None

    class Due:
        async def list_due(self, now: datetime, limit: int) -> tuple[DueNoCiCandidate, ...]:
            return (DueNoCiCandidate(_PR, _HEAD),)

        async def exclude(self, candidate: DueNoCiCandidate) -> None:
            return None

    asyncio.run(
        SweepNoCi(uow_factory=candidates_uow(Due()), enqueuer=enqueue, now=lambda: _NOW).execute()
    )

    assert store.actors == [
        "octocat",
        "dependabot[bot]",
        "labeler",
        None,
        UNSET,
        UNSET,
    ]


@pytest.mark.parametrize(
    ("label", "action"), [("bug", "labeled"), ("ai-review", "unlabeled"), ("AI-review", "labeled")]
)
def test_a_foreign_label_or_action_is_reported_without_enqueueing(label: str, action: str) -> None:
    enqueuer = OutcomeEnqueuer([])
    trigger = TriggerFromDelivery(uow_factory=targets_uow(OutcomeTargets()), enqueuer=enqueuer)

    outcome = asyncio.run(trigger.on_label(PullRequestLabelEvent(_outcome_event(action), label)))

    assert outcome == RunTriggerOutcome("not an ai-review labeled action")
    assert enqueuer.calls == []


def test_a_ci_event_reports_every_target_and_the_absence_of_one() -> None:
    other = UUID("77777777-7777-7777-7777-777777777777")
    enqueuer = OutcomeEnqueuer(
        [
            EnqueueResult(EnqueueStatus.ENQUEUED, _RUN),
            EnqueueResult(EnqueueStatus.INELIGIBLE, reason="waiting_for_ci"),
        ]
    )
    trigger = TriggerFromDelivery(
        uow_factory=targets_uow(OutcomeTargets(ci=(_PR, other))), enqueuer=enqueuer
    )
    event = CiTriggerEvent(17, 101, _HEAD, "check_suite")

    outcome = asyncio.run(trigger.on_ci(event))

    assert outcome == RunTriggerOutcome(
        f"pr={_PR} head=aaaaaaa: enqueued run={_RUN}; "
        f"pr={other} head=aaaaaaa: ineligible (waiting_for_ci)"
    )
    assert enqueuer.calls == [(_PR, _HEAD), (other, _HEAD)]
    nobody = TriggerFromDelivery(
        uow_factory=targets_uow(OutcomeTargets(ci=())), enqueuer=OutcomeEnqueuer([])
    )
    assert asyncio.run(nobody.on_ci(event)) == RunTriggerOutcome(
        "no open pull request at this head"
    )


@pytest.mark.parametrize(
    ("gate", "detail", "expected"),
    [
        (
            EligibilityReason.CI_BLOCKED,
            "check suite app=5111174 queued",
            f"pr={_PR} head=aaaaaaa: ineligible (ci_blocked: check suite app=5111174 queued)",
        ),
        (
            EligibilityReason.CI_BLOCKED,
            "check suite app=8 completed/timed_out (+1 more)",
            f"pr={_PR} head=aaaaaaa: ineligible "
            "(ci_blocked: check suite app=8 completed/timed_out (+1 more))",
        ),
        (
            EligibilityReason.CI_BLOCKED,
            "check suite app=8 completed/?",
            f"pr={_PR} head=aaaaaaa: ineligible (ci_blocked: check suite app=8 completed/?)",
        ),
        (
            EligibilityReason.CI_BLOCKED,
            "commit status failure",
            f"pr={_PR} head=aaaaaaa: ineligible (ci_blocked: commit status failure)",
        ),
        (
            EligibilityReason.CI_BLOCKED,
            "commit status ?",
            f"pr={_PR} head=aaaaaaa: ineligible (ci_blocked: commit status ?)",
        ),
        (
            EligibilityReason.WAITING_FOR_CI,
            "no CI yet",
            f"pr={_PR} head=aaaaaaa: ineligible (waiting_for_ci: no CI yet)",
        ),
        (
            EligibilityReason.WAITING_FOR_CI,
            "no CI yet, label or head time unknown",
            f"pr={_PR} head=aaaaaaa: ineligible "
            "(waiting_for_ci: no CI yet, label or head time unknown)",
        ),
        (
            EligibilityReason.WAITING_FOR_CI,
            "no CI yet, auto start at 2026-09-28T12:02:00+00:00",
            f"pr={_PR} head=aaaaaaa: ineligible "
            "(waiting_for_ci: no CI yet, auto start at 2026-09-28T12:02:00+00:00)",
        ),
    ],
)
def test_an_ineligible_outcome_names_what_blocks_or_delays_the_gate(
    gate: EligibilityReason, detail: str, expected: str
) -> None:
    decision = CiEligibility(False, gate, _HEAD, detail=detail)
    use_case, _ = _enqueue(eligibility=Eligibility(decision=decision))
    trigger = TriggerFromDelivery(uow_factory=targets_uow(OutcomeTargets()), enqueuer=use_case)

    assert asyncio.run(trigger.on_pr(_outcome_event("synchronize"))) == RunTriggerOutcome(expected)
    assert asyncio.run(
        trigger.on_ci(CiTriggerEvent(17, 101, _HEAD, "check_suite"))
    ) == RunTriggerOutcome(expected)


@pytest.fixture
def webhook_run_database() -> Iterator[tuple[str, str]]:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip("set TEST_DATABASE_URL to run PostgreSQL integration tests")
    schema = f"test_webhook_run_{uuid4().hex}"
    engine = create_engine(database_url)
    try:
        with engine.connect() as connection:
            connection.execute(CreateSchema(schema))
            connection.execute(text(f'SET search_path TO "{schema}"'))
            connection.commit()
            config = Config("alembic.ini")
            config.attributes["connection"] = connection
            command.upgrade(config, "head")
            connection.execute(
                text(
                    "INSERT INTO workspaces (id, name, daily_budget_usd) "
                    "VALUES (:id, 'Webhook run test', 0)"
                ),
                {"id": _WS},
            )
            connection.execute(
                text(
                    "INSERT INTO provider_installations "
                    "(id, workspace_id, provider, external_id, metadata) "
                    "VALUES (:id, :workspace_id, 'github', 17, '{}'::jsonb)"
                ),
                {"id": _INSTALLATION, "workspace_id": _WS},
            )
            installation_id = connection.execute(
                text("SELECT id FROM provider_installations WHERE external_id = 17")
            ).scalar_one()
            connection.execute(
                text(
                    "INSERT INTO repositories "
                    "(id, provider_installation_id, external_id, full_name, "
                    "default_branch, web_url, wait_for_ci) "
                    "VALUES (:id, :installation_id, 101, 'octo/repo', 'main', "
                    "'https://github.com/octo/repo', 'always')"
                ),
                {"id": _REPO, "installation_id": installation_id},
            )
            connection.execute(
                text(
                    "INSERT INTO prompt_versions "
                    "(id, key, version, content, checksum, is_active) "
                    "VALUES (:id, 'review.system', 1, 'system', :checksum, true)"
                ),
                {"id": _PROMPT, "checksum": "a" * 64},
            )
            connection.execute(
                text(
                    "INSERT INTO rule_versions "
                    "(id, repository_id, version, rules, checksum, is_active) "
                    "VALUES (:id, :repository_id, 1, '[]'::jsonb, :checksum, true)"
                ),
                {"id": _RULE, "repository_id": _REPO, "checksum": "b" * 64},
            )
            connection.execute(
                text(
                    "INSERT INTO code_changes "
                    "(id, repository_id, external_id, external_number, title, source_branch, "
                    "target_branch, base_sha, head_sha, state, web_url, reviewer_requested, "
                    "reviewer_requested_at, ai_review_labeled, ai_review_labeled_at, "
                    "head_first_seen_at, provider_updated_at) "
                    "VALUES (:id, :repository_id, 901, 7, 'Test PR', 'feature', 'main', "
                    ":base_sha, :head_sha, 'open', 'https://github.com/octo/repo/pull/7', "
                    "true, :now, true, :now, :now, :now)"
                ),
                {
                    "id": _PR,
                    "repository_id": _REPO,
                    "base_sha": _BASE,
                    "head_sha": _HEAD,
                    "now": _NOW,
                },
            )
            connection.commit()
            yield database_url, schema
            connection.rollback()
            connection.execute(text("SET search_path TO public"))
            connection.execute(DropSchema(schema, cascade=True))
            connection.commit()
    finally:
        engine.dispose()


@pytest.mark.integration
def test_postgres_enqueue_race_terminal_duplicate_rollback_and_notify(
    webhook_run_database: tuple[str, str],
) -> None:
    database_url, schema = webhook_run_database

    @dataclass
    class ConfirmedPublisher:
        messages: list[PendingRunMessage] = field(default_factory=list)

        async def publish_confirmed(
            self,
            message: PendingRunMessage,
            *,
            kind: RunPublicationKind = RunPublicationKind.QUEUED,
        ) -> None:
            assert kind is RunPublicationKind.QUEUED
            self.messages.append(message)

    async def exercise() -> tuple[UUID, UUID]:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        publisher = ConfirmedPublisher()
        try:
            # An uncommitted insert and pg_notify must both disappear on rollback.
            async with SqlAlchemyWebhookRunUnitOfWork(sessions) as uow:
                candidate = await uow.runs.lock_candidate(_PR)
                assert isinstance(candidate, RunInsertCandidate)
                assert candidate == _insert_candidate()
                message = await uow.runs.insert_webhook_run(candidate, _NOW)
                assert isinstance(message, PendingRunMessage)
                await uow.runs.notify_run_updated(message.run_id, _WS, "queued")
                rolled_back_run_id = message.run_id
            async with sessions() as session:
                assert await session.scalar(select(Run.id)) is None

            trigger = TryEnqueueWebhookRun(
                eligibility=Eligibility(),
                uow_factory=lambda: SqlAlchemyWebhookRunUnitOfWork(sessions),
                publisher=publisher,
                now=lambda: _NOW,
            )
            results = await asyncio.gather(trigger.execute(_PR, _HEAD), trigger.execute(_PR, _HEAD))
            assert sorted(result.status.value for result in results) == ["duplicate", "enqueued"]
            # The loser waits on the PR row lock and then finds the winner's active Run.
            assert [r.reason for r in results if r.status == EnqueueStatus.DUPLICATE] == [
                "active_run"
            ]
            async with sessions() as session:
                rows = (await session.scalars(select(Run))).all()
                assert len(rows) == 1
                assert rows[0].head_sha == _HEAD
                assert rows[0].base_sha == _BASE
                assert rows[0].base_ref == "main"
                assert rows[0].rule_version_id == _RULE
                assert rows[0].prompt_version_id == _PROMPT
                assert rows[0].message_published_at is not None
                run_id = rows[0].id
                rows[0].state = RunState.SUCCEEDED
                await session.commit()
            assert await trigger.execute(_PR, _HEAD) == EnqueueResult(
                EnqueueStatus.DUPLICATE, reason="head_already_reviewed"
            )
            assert len(publisher.messages) == 1
            assert publisher.messages[0].run_id == run_id
            return rolled_back_run_id, run_id
        finally:
            await engine.dispose()

    with psycopg.connect(
        database_url.replace("postgresql+psycopg://", "postgresql://"), autocommit=True
    ) as listener:
        listener.execute("LISTEN run_updated")
        rolled_back_run_id, published_run_id = asyncio.run(exercise())
        notifications = list(listener.notifies(timeout=1.0))
    # Another test run against the same database notifies on the same channel.
    own = {str(rolled_back_run_id), str(published_run_id)}
    payloads = [json.loads(notification.payload) for notification in notifications]
    assert [payload for payload in payloads if payload["run_id"] in own] == [
        {"run_id": str(published_run_id), "workspace_id": str(_WS), "status": "queued"}
    ]


@pytest.mark.integration
def test_postgres_lock_candidate_names_what_is_missing(
    webhook_run_database: tuple[str, str],
) -> None:
    database_url, schema = webhook_run_database

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async def lock(code_change_id: UUID = _PR) -> RunInsertCandidate | CandidateMiss:
            async with SqlAlchemyWebhookRunUnitOfWork(sessions) as uow:
                return await uow.runs.lock_candidate(code_change_id)

        async def set_active(table: str, active: bool) -> None:
            async with sessions() as session:
                await session.execute(
                    text(f"UPDATE {table} SET is_active = :active"), {"active": active}
                )
                await session.commit()

        async def set_installation_provider(provider: str) -> None:
            async with sessions() as session:
                await session.execute(
                    text("UPDATE provider_installations SET provider = :provider"),
                    {"provider": provider},
                )
                await session.commit()

        try:
            assert await lock() == _insert_candidate()
            assert await lock(uuid4()) is CandidateMiss.PULL_REQUEST_GONE
            # repository_gone cannot happen here: code_changes.repository_id is a NOT NULL
            # foreign key, and repositories.provider_installation_id is one too, so only a
            # non-GitHub installation is left for missing_installation.
            await set_installation_provider("gitlab")
            assert await lock() is CandidateMiss.MISSING_INSTALLATION
            await set_installation_provider("github")
            await set_active("rule_versions", False)
            assert await lock() is CandidateMiss.MISSING_RULES
            await set_active("rule_versions", True)
            await set_active("prompt_versions", False)
            assert await lock() is CandidateMiss.MISSING_PROMPT
            await set_active("prompt_versions", True)
            assert await lock() == _insert_candidate()
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_postgres_pending_replay_excludes_superseded_closed_and_disabled(
    webhook_run_database: tuple[str, str],
) -> None:
    database_url, schema = webhook_run_database

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        run_id = uuid4()
        try:
            async with sessions() as session:
                session.add(
                    Run(
                        id=run_id,
                        code_change_id=_PR,
                        origin_provider_installation_id=_INSTALLATION,
                        base_sha=_BASE,
                        base_ref="main",
                        head_sha=_HEAD,
                        state=RunState.QUEUED,
                        trigger="webhook",
                        idempotency_key="c" * 64,
                        engine=Engine.FAST,
                        rule_version_id=_RULE,
                        prompt_version_id=_PROMPT,
                        attempt=0,
                        available_at=_NOW,
                        created_at=_NOW,
                    )
                )
                await session.commit()

            async def pending() -> tuple[PendingRunMessage, ...]:
                async with SqlAlchemyWebhookRunUnitOfWork(sessions) as uow:
                    return await uow.runs.pending_messages(10)

            assert [message.run_id for message in await pending()] == [run_id]
            async with sessions() as session:
                pr = await session.get(CodeChange, _PR)
                assert pr is not None and pr.reviewer_requested is True
                pr.ai_review_labeled = False
                pr.ai_review_labeled_at = None
                await session.commit()
            assert await pending() == ()
            detached = await SqlAlchemyEligibilityCandidateStore(sessions).get(_PR)
            assert detached is not None and detached.ai_review_labeled is False
            async with SqlAlchemyWebhookRunUnitOfWork(sessions) as uow:
                locked = await uow.runs.lock_candidate(_PR)
                assert isinstance(locked, RunInsertCandidate)
                assert locked.ci.ai_review_labeled is False
            async with sessions() as session:
                pr = await session.get(CodeChange, _PR)
                assert pr is not None
                pr.ai_review_labeled = True
                pr.ai_review_labeled_at = _NOW
                await session.commit()
            assert [message.run_id for message in await pending()] == [run_id]
            async with sessions() as session:
                pr = await session.get(CodeChange, _PR)
                assert pr is not None
                pr.head_sha = "c" * 40
                await session.commit()
            assert await pending() == ()
            async with sessions() as session:
                pr = await session.get(CodeChange, _PR)
                assert pr is not None
                pr.head_sha = _HEAD
                pr.state = CodeChangeState.CLOSED
                await session.commit()
            assert await pending() == ()
            async with sessions() as session:
                pr = await session.get(CodeChange, _PR)
                repo = await session.get(Repository, _REPO)
                assert pr is not None and repo is not None
                pr.state = CodeChangeState.OPEN
                repo.enabled = False
                await session.commit()
            assert await pending() == ()
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_postgres_no_ci_sweep_enqueues_once_and_skips_later_rest_calls(
    webhook_run_database: tuple[str, str],
) -> None:
    database_url, schema = webhook_run_database

    @dataclass
    class GitHubRest:
        calls: list[tuple[int, str, str]] = field(default_factory=list)

        async def get_current_head_ci(
            self,
            installation_id: int,
            repository_full_name: str,
            head_sha: str,
            *,
            checkpoint: CiProviderCheckpoint,
        ) -> CiSnapshot:
            self.calls.append((installation_id, repository_full_name, head_sha))
            return CiSnapshot(head_sha, (), "success", 0)

    @dataclass
    class Publisher:
        async def publish_confirmed(
            self,
            message: PendingRunMessage,
            *,
            kind: RunPublicationKind = RunPublicationKind.QUEUED,
        ) -> None:
            assert kind is RunPublicationKind.QUEUED

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        rest = GitHubRest()
        try:
            async with sessions() as session:
                repository = await session.get(Repository, _REPO)
                assert repository is not None
                repository.wait_for_ci = WaitForCi.AUTO
                await session.commit()
            enqueuer = TryEnqueueWebhookRun(
                eligibility=DetermineCiEligibility(
                    candidates=SqlAlchemyEligibilityCandidateStore(sessions),
                    ci=rest,
                    own_app_id=23,
                    now=lambda: _NOW + timedelta(minutes=2),
                ),
                uow_factory=lambda: SqlAlchemyWebhookRunUnitOfWork(sessions),
                publisher=Publisher(),
                now=lambda: _NOW + timedelta(minutes=2),
            )
            sweep = SweepNoCi(
                uow_factory=lambda: SqlAlchemySweepNoCiUnitOfWork(sessions),
                enqueuer=enqueuer,
                now=lambda: _NOW + timedelta(minutes=2),
            )

            assert await sweep.execute() == 1
            assert rest.calls == [(17, "octo/repo", _HEAD)]
            async with sessions() as session:
                assert len((await session.scalars(select(Run))).all()) == 1
            assert await sweep.execute() == 0
            assert rest.calls == [(17, "octo/repo", _HEAD)]
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_postgres_ci_event_cache_only_updates_current_head_for_check_suite_and_status(
    webhook_run_database: tuple[str, str],
) -> None:
    database_url, schema = webhook_run_database

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        def uow_factory() -> SqlAlchemyRunTriggerUnitOfWork:
            return SqlAlchemyRunTriggerUnitOfWork(sessions)

        try:
            async with uow_factory() as uow:
                assert (
                    await uow.targets.for_ci(CiTriggerEvent(17, 101, "c" * 40, "check_suite")) == ()
                )
                await uow.commit()
            async with sessions() as session:
                pr = await session.get(CodeChange, _PR)
                assert pr is not None and pr.ci_status == {}

            async with uow_factory() as uow:
                assert await uow.targets.for_ci(CiTriggerEvent(17, 101, _HEAD, "check_suite")) == (
                    _PR,
                )
                await uow.commit()
            async with sessions() as session:
                pr = await session.get(CodeChange, _PR)
                assert pr is not None and pr.ci_status == {"event": "check_suite"}

            async with uow_factory() as uow:
                assert await uow.targets.for_ci(CiTriggerEvent(17, 101, _HEAD, "status")) == (_PR,)
                await uow.commit()
            async with sessions() as session:
                pr = await session.get(CodeChange, _PR)
                assert pr is not None and pr.ci_status == {"event": "status"}
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_postgres_no_ci_sweep_races_current_head_check_suite_to_one_run(
    webhook_run_database: tuple[str, str],
) -> None:
    database_url, schema = webhook_run_database

    @dataclass
    class GitHubRest:
        calls: int = 0

        async def get_current_head_ci(
            self,
            installation_id: int,
            repository_full_name: str,
            head_sha: str,
            *,
            checkpoint: CiProviderCheckpoint,
        ) -> CiSnapshot:
            self.calls += 1
            return CiSnapshot(head_sha, (), "success", 0)

    @dataclass
    class Publisher:
        async def publish_confirmed(
            self,
            message: PendingRunMessage,
            *,
            kind: RunPublicationKind = RunPublicationKind.QUEUED,
        ) -> None:
            assert kind is RunPublicationKind.QUEUED

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        rest = GitHubRest()
        try:
            async with sessions() as session:
                repository = await session.get(Repository, _REPO)
                assert repository is not None
                repository.wait_for_ci = WaitForCi.AUTO
                await session.commit()
            enqueuer = TryEnqueueWebhookRun(
                eligibility=DetermineCiEligibility(
                    candidates=SqlAlchemyEligibilityCandidateStore(sessions),
                    ci=rest,
                    own_app_id=23,
                    now=lambda: _NOW + timedelta(minutes=2),
                ),
                uow_factory=lambda: SqlAlchemyWebhookRunUnitOfWork(sessions),
                publisher=Publisher(),
                now=lambda: _NOW + timedelta(minutes=2),
            )
            sweep = SweepNoCi(
                uow_factory=lambda: SqlAlchemySweepNoCiUnitOfWork(sessions),
                enqueuer=enqueuer,
                now=lambda: _NOW + timedelta(minutes=2),
            )
            trigger = TriggerFromDelivery(
                uow_factory=lambda: SqlAlchemyRunTriggerUnitOfWork(sessions),
                enqueuer=enqueuer,
            )

            await asyncio.gather(
                sweep.execute(), trigger.on_ci(CiTriggerEvent(17, 101, _HEAD, "check_suite"))
            )
            async with sessions() as session:
                runs = (await session.scalars(select(Run))).all()
                pr = await session.get(CodeChange, _PR)
                assert len(runs) == 1
                assert pr is not None and pr.ci_status == {"event": "check_suite"}
            assert rest.calls >= 1
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_postgres_no_ci_sweep_excludes_failed_candidate_until_state_changes(
    webhook_run_database: tuple[str, str],
) -> None:
    database_url, schema = webhook_run_database

    @dataclass
    class RestDecision:
        calls: list[tuple[UUID, str]] = field(default_factory=list)

        async def execute(
            self,
            code_change_id: UUID,
            expected_head_sha: str,
            *,
            expected_installation_external_id: int | None = None,
            triggered_by: str | None | UnsetType = UNSET,
        ) -> EnqueueResult:
            self.calls.append((code_change_id, expected_head_sha))
            return EnqueueResult(EnqueueStatus.INELIGIBLE)

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        rest = RestDecision()
        try:
            async with sessions() as session:
                repository = await session.get(Repository, _REPO)
                pr = await session.get(CodeChange, _PR)
                assert repository is not None and pr is not None
                repository.wait_for_ci = WaitForCi.AUTO
                pr.ai_review_labeled = True
                pr.ai_review_labeled_at = _NOW
                pr.head_first_seen_at = _NOW
                pr.ci_status = {}
                await session.commit()
            sweep = SweepNoCi(
                uow_factory=lambda: SqlAlchemySweepNoCiUnitOfWork(sessions),
                enqueuer=rest,
                now=lambda: _NOW + timedelta(minutes=2),
            )
            assert await sweep.execute() == 1
            assert rest.calls == [(_PR, _HEAD)]
            assert await sweep.execute() == 0
            assert rest.calls == [(_PR, _HEAD)]
            async with sessions() as session:
                pr = await session.get(CodeChange, _PR)
                assert pr is not None
                pr.ci_status = {}
                await session.commit()
            assert await sweep.execute() == 1
            assert rest.calls == [(_PR, _HEAD), (_PR, _HEAD)]
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
def test_postgres_projection_cancels_queued_and_flags_running_run(
    webhook_run_database: tuple[str, str],
) -> None:
    database_url, schema = webhook_run_database

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        queued_id, running_id = uuid4(), uuid4()
        projector = ProjectGitHubPullRequest(
            uow_factory=lambda: SqlAlchemyPullRequestProjectionUnitOfWork(sessions),
            bot_login="reviewer[bot]",
            now=lambda: _NOW + timedelta(minutes=3),
        )

        def event(action: str, head_sha: str, minute: int) -> PullRequestEvent:
            return PullRequestEvent(
                action=action,
                installation_external_id=17,
                repository_external_id=101,
                external_id=901,
                number=7,
                title="Test PR",
                description=None,
                author_login="octo",
                web_url="https://github.com/octo/repo/pull/7",
                source_branch="feature",
                target_branch="main",
                base_sha=_BASE,
                head_sha=head_sha,
                state=PullRequestState.CLOSED if action == "closed" else PullRequestState.OPEN,
                provider_updated_at=_NOW + timedelta(minutes=minute),
            )

        async def seed_run(run_id: UUID, head_sha: str, state: RunState) -> None:
            async with sessions() as session:
                session.add(
                    Run(
                        id=run_id,
                        code_change_id=_PR,
                        base_sha=_BASE,
                        base_ref="main",
                        head_sha=head_sha,
                        state=state,
                        trigger="webhook",
                        idempotency_key=("d" if state == RunState.QUEUED else "e") * 64,
                        engine=Engine.FAST,
                        rule_version_id=_RULE,
                        prompt_version_id=_PROMPT,
                        attempt=0,
                        available_at=_NOW,
                        created_at=_NOW,
                    )
                )
                await session.commit()

        try:
            await seed_run(queued_id, _HEAD, RunState.QUEUED)
            await projector.execute(event("synchronize", "c" * 40, 1))
            async with sessions() as session:
                queued = await session.get(Run, queued_id)
                assert queued is not None
                assert queued.state == RunState.CANCELLED
                assert queued.error_code == "superseded"
                assert queued.finished_at is not None

            await seed_run(running_id, "c" * 40, RunState.RUNNING)
            await projector.execute(event("closed", "c" * 40, 2))
            async with sessions() as session:
                running = await session.get(Run, running_id)
                assert running is not None
                assert running.state == RunState.RUNNING
                assert running.cancel_requested is True
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.integration
@pytest.mark.parametrize("state", [RunState.RUNNING, RunState.PUBLISHING])
@pytest.mark.parametrize(
    ("head", "cancel_requested", "status"),
    [
        ("c" * 40, True, "deferred"),
        ("c" * 40, False, "duplicate"),
        ("a" * 40, True, "duplicate"),
        ("a" * 40, False, "duplicate"),
    ],
)
def test_postgres_old_head_cancellation_is_temporary_enqueue_blocker(
    webhook_run_database: tuple[str, str],
    state: RunState,
    head: str,
    cancel_requested: bool,
    status: str,
) -> None:
    database_url, schema = webhook_run_database

    async def exercise() -> None:
        engine = create_async_engine(
            database_url, connect_args={"options": f"-csearch_path={schema}"}
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        class ConfirmedPublisher:
            async def publish_confirmed(
                self,
                message: PendingRunMessage,
                *,
                kind: RunPublicationKind = RunPublicationKind.QUEUED,
            ) -> None:
                raise AssertionError("B cannot publish before A becomes terminal")

        try:
            async with sessions.begin() as session:
                session.add(
                    Run(
                        id=_RUN,
                        code_change_id=_PR,
                        base_sha=_BASE,
                        base_ref="main",
                        head_sha=head,
                        state=state,
                        trigger="webhook",
                        idempotency_key="f" * 64,
                        engine=Engine.FAST,
                        rule_version_id=_RULE,
                        prompt_version_id=_PROMPT,
                        attempt=1,
                        available_at=_NOW,
                        created_at=_NOW,
                        cancel_requested=cancel_requested,
                    )
                )
            enqueuer = TryEnqueueWebhookRun(
                eligibility=Eligibility(),
                uow_factory=lambda: SqlAlchemyWebhookRunUnitOfWork(sessions),
                publisher=ConfirmedPublisher(),
                now=lambda: _NOW,
            )
            result = await enqueuer.execute(_PR, _HEAD)
            assert result.status == status
            assert result.reason == "active_run"
            assert result.run_id is None
            async with sessions() as session:
                runs = (await session.scalars(select(Run))).all()
                assert [(run.head_sha, run.state.value) for run in runs] == [(head, state.value)]
        finally:
            await engine.dispose()

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "other_result",
    [
        EnqueueResult(EnqueueStatus.ENQUEUED, _RUN),
        EnqueueResult(EnqueueStatus.DUPLICATE, reason="head_already_reviewed"),
    ],
)
@pytest.mark.parametrize("deferred_first", [False, True])
def test_ci_delivery_retains_retry_intent_when_any_target_waits(
    other_result: EnqueueResult, deferred_first: bool
) -> None:
    other = UUID("77777777-7777-7777-7777-777777777777")
    deferred = EnqueueResult(EnqueueStatus.DEFERRED, reason="active_run")
    enqueuer = OutcomeEnqueuer(
        [deferred, other_result] if deferred_first else [other_result, deferred]
    )
    trigger = TriggerFromDelivery(
        uow_factory=targets_uow(OutcomeTargets(ci=(_PR, other))), enqueuer=enqueuer
    )
    outcome = asyncio.run(trigger.on_ci(CiTriggerEvent(17, 101, _HEAD, "check_suite")))
    assert outcome.retry_required is True
    assert "deferred (active_run)" in outcome.detail
    assert "; " in outcome.detail
    assert enqueuer.calls == [(_PR, _HEAD), (other, _HEAD)]


@pytest.mark.parametrize("action", ["synchronize", "labeled"])
def test_pr_and_label_triggers_return_structured_retry_intent(action: str) -> None:
    trigger = TriggerFromDelivery(
        uow_factory=targets_uow(OutcomeTargets()),
        enqueuer=OutcomeEnqueuer([EnqueueResult(EnqueueStatus.DEFERRED, reason="active_run")]),
    )
    event = _outcome_event(action)
    outcome = asyncio.run(
        trigger.on_label(PullRequestLabelEvent(event, "ai-review"))
        if action == "labeled"
        else trigger.on_pr(event)
    )
    assert outcome == RunTriggerOutcome(
        f"pr={_PR} head=aaaaaaa: deferred (active_run)", retry_required=True
    )


@pytest.mark.integration
def test_postgres_no_ci_selection_excludes_legacy_gitlab_auto_before_limit(
    webhook_run_database: tuple[str, str],
) -> None:
    database_url, schema = webhook_run_database

    async def scenario() -> None:
        engine = create_async_engine(
            database_url,
            connect_args={"options": f"-csearch_path={schema}"},
            pool_size=1,
            max_overflow=0,
        )
        sessions = async_sessionmaker(engine)
        other_installation, other_repository = uuid4(), uuid4()
        # This UUID sorts before the positive GitHub candidate to expose post-LIMIT filtering.
        other_change = UUID("00000000-0000-0000-0000-000000000001")
        try:
            async with sessions.begin() as session:
                await session.execute(text("UPDATE repositories SET wait_for_ci='auto'"))
                await session.execute(
                    text(
                        "INSERT INTO provider_installations "
                        "(id,workspace_id,provider,external_id,metadata) "
                        "VALUES (:id,:ws,'gitlab',17,'{}'::jsonb)"
                    ),
                    {"id": other_installation, "ws": _WS},
                )
                await session.execute(
                    text(
                        "INSERT INTO repositories "
                        "(id,provider_installation_id,external_id,full_name,"
                        "default_branch,web_url,wait_for_ci) VALUES (:id,:pi,101,'legacy/gitlab',"
                        "'main','https://gitlab.com/legacy/gitlab','auto')"
                    ),
                    {"id": other_repository, "pi": other_installation},
                )
                await session.execute(
                    text(
                        "INSERT INTO code_changes "
                        "(id,repository_id,external_id,external_number,title,"
                        "source_branch,target_branch,base_sha,head_sha,state,web_url,"
                        "ai_review_labeled,"
                        "ai_review_labeled_at,head_first_seen_at,ci_status) VALUES "
                        "(:id,:repo,902,8,"
                        "'legacy GL','feature','main',:base,:head,'open','https://gitlab.com/mr',"
                        "true,:now,:now,'{}'::jsonb)"
                    ),
                    {
                        "id": other_change,
                        "repo": other_repository,
                        "base": _BASE,
                        "head": _HEAD,
                        "now": _NOW,
                    },
                )
            async with SqlAlchemySweepNoCiUnitOfWork(sessions) as uow:
                due = await uow.candidates.list_due(_NOW + timedelta(minutes=3), 1)
            assert [(item.code_change_id, item.head_sha) for item in due] == [(_PR, _HEAD)]
            async with sessions() as session:
                assert await session.scalar(text("SELECT count(*) FROM runs")) == 0
                assert (
                    await session.scalar(
                        text("SELECT ci_status FROM code_changes WHERE id=:id"),
                        {"id": other_change},
                    )
                    == {}
                )
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.parametrize("mutation", ["unchanged", "gitlab", "deleted", "unavailable"])
def test_postgres_no_ci_exclusion_rechecks_active_github_after_detached_selection(
    webhook_run_database: tuple[str, str],
    mutation: str,
) -> None:
    database_url, schema = webhook_run_database

    async def scenario() -> None:
        engine = create_async_engine(
            database_url,
            connect_args={"options": f"-csearch_path={schema}"},
            pool_size=1,
            max_overflow=0,
        )
        sessions = async_sessionmaker(engine)
        try:
            async with sessions.begin() as session:
                await session.execute(text("UPDATE repositories SET wait_for_ci='auto'"))

            class InterleavingEnqueuer:
                async def execute(
                    self,
                    code_change_id: UUID,
                    expected_head_sha: str,
                    *,
                    triggered_by: str | None | UnsetType = UNSET,
                ) -> EnqueueResult:
                    assert (code_change_id, expected_head_sha) == (_PR, _HEAD)
                    async with sessions.begin() as session:
                        if mutation == "gitlab":
                            replacement = uuid4()
                            # Adversarial fixture-only current-parent replacement, not management.
                            await session.execute(
                                text(
                                    "INSERT INTO provider_installations "
                                    "(id,workspace_id,provider,external_id,metadata) "
                                    "VALUES (:id,:ws,'gitlab',17,'{}'::jsonb)"
                                ),
                                {"id": replacement, "ws": _WS},
                            )
                            await session.execute(
                                text("UPDATE repositories SET provider_installation_id=:id"),
                                {"id": replacement},
                            )
                        elif mutation == "deleted":
                            await session.execute(
                                text("UPDATE provider_installations SET deleted_at=now()")
                            )
                        elif mutation == "unavailable":
                            await session.execute(
                                text("UPDATE repositories SET installation_available=false")
                            )
                    return EnqueueResult(EnqueueStatus.INELIGIBLE)

            sweep = SweepNoCi(
                uow_factory=lambda: SqlAlchemySweepNoCiUnitOfWork(sessions),
                enqueuer=InterleavingEnqueuer(),
                now=lambda: _NOW + timedelta(minutes=3),
            )
            assert await asyncio.wait_for(sweep.execute(), 5) == 1
            async with sessions() as session:
                assert await session.scalar(text("SELECT ci_status FROM code_changes")) == (
                    {"sweep": "excluded"} if mutation == "unchanged" else {}
                )
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.parametrize(
    "mutation", ["unchanged", "unlabeled", "deleted", "null_origin", "other_github", "gitlab"]
)
def test_postgres_pending_github_requires_original_active_origin_and_real_label(
    webhook_run_database: tuple[str, str],
    mutation: str,
) -> None:
    database_url, schema = webhook_run_database

    async def scenario() -> None:
        engine = create_async_engine(
            database_url,
            connect_args={"options": f"-csearch_path={schema}"},
            pool_size=1,
            max_overflow=0,
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with SqlAlchemyWebhookRunUnitOfWork(sessions) as uow:
                candidate = await uow.runs.lock_candidate(_PR)
                assert isinstance(candidate, RunInsertCandidate)
                inserted = await uow.runs.insert_webhook_run(candidate, _NOW)
                assert isinstance(inserted, PendingRunMessage)
                await uow.commit()
            async with sessions.begin() as session:
                if mutation == "unlabeled":
                    await session.execute(text("UPDATE code_changes SET ai_review_labeled=false"))
                elif mutation == "deleted":
                    await session.execute(
                        text("UPDATE provider_installations SET deleted_at=now()")
                    )
                elif mutation == "null_origin":
                    await session.execute(
                        text("UPDATE runs SET origin_provider_installation_id=NULL")
                    )
                elif mutation in {"other_github", "gitlab"}:
                    workspace, replacement = uuid4(), uuid4()
                    await session.execute(
                        text(
                            "INSERT INTO workspaces (id,name,daily_budget_usd) VALUES "
                            "(:id,'replacement',7)"
                        ),
                        {"id": workspace},
                    )
                    await session.execute(
                        text(
                            "INSERT INTO provider_installations "
                            "(id,workspace_id,provider,external_id,metadata) VALUES "
                            "(:id,:ws,:provider,99,'{}'::jsonb)"
                        ),
                        {
                            "id": replacement,
                            "ws": workspace,
                            "provider": "github" if mutation == "other_github" else "gitlab",
                        },
                    )
                    # Fixture-only changed tenant/provider/project; historical origin stays A.
                    await session.execute(
                        text(
                            "UPDATE repositories SET "
                            "provider_installation_id=:id,external_id=909,full_name='repl"
                            "acement/project'"
                        ),
                        {"id": replacement},
                    )
            async with SqlAlchemyWebhookRunUnitOfWork(sessions) as uow:
                pending = await uow.runs.pending_messages(1)
            assert pending == ((inserted,) if mutation == "unchanged" else ())
            async with sessions() as session:
                assert await session.scalar(text("SELECT count(*) FROM runs")) == 1
                assert await session.scalar(text("SELECT message_published_at FROM runs")) is None
        finally:
            await engine.dispose()

    asyncio.run(scenario())
