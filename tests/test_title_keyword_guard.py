"""Unit tests for #447 Part 2: RunGuard skip, check-run text, and provider dispatchers."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.modules.integrations.bitbucket.api.dispatch import BitbucketWebhookDispatchAdapter
from app.modules.integrations.gitlab.api.dispatch import GitLabWebhookDispatchAdapter
from app.modules.integrations.gitlab.application.webhook_receipts import prepare_gitlab_receipt
from app.modules.integrations.webhooks.application.github_installation_dispatch import (
    GitHubDispatchEvent,
    GitHubInstallationDeliveryDispatcher,
    GitHubInstallationResolver,
    InstallationDeliveryDispatchStatus,
    InstallationOnboardingHandler,
)
from app.modules.integrations.webhooks.application.receive_github_delivery import WebhookReceipt
from app.modules.reviews.application.check_runs import (
    CheckRunReport,
    CheckRunTarget,
    CheckRunView,
    RunProviderCheckpoint,
    check_run_view,
    failure_reason,
)
from app.modules.reviews.application.determine_ci_eligibility import WebhookRunIdentity
from app.modules.reviews.application.handle_review_run import (
    ClaimedAttempt,
    DeliveryOutcome,
    HandleReviewRun,
    ProviderStatusNotifiers,
    RunGuardSnapshot,
)
from app.modules.reviews.application.project_bitbucket_pull_request import (
    BitbucketProjectionOutcome,
    BitbucketPullRequestCommand,
    ProjectedBitbucketPullRequest,
)
from app.modules.reviews.application.project_github_pull_request import (
    PullRequestEvent,
    PullRequestLabelEvent,
    PullRequestProjectionStatus,
    PullRequestState,
)
from app.modules.reviews.application.project_gitlab_merge_request import (
    GitLabMergeRequestCommand,
    GitLabMergeRequestHandlingResult,
)
from app.modules.reviews.application.trigger_from_delivery import (
    ProjectedPullRequestTarget,
    TriggerFromDelivery,
)
from app.modules.reviews.application.try_enqueue_webhook_run import (
    UNSET,
    EnqueueResult,
    EnqueueStatus,
    PendingRunMessage,
    UnsetType,
)
from tests.review_run_worker_fakes import HEAD, NOW, RUN, FakeRun, FakeStore, FakeUow


@dataclass
class _TitleKeywordCheckRuns:
    views: list[tuple[CheckRunTarget, CheckRunView]] = field(default_factory=list)

    async def upsert(
        self, target: CheckRunTarget, view: CheckRunView, *, checkpoint: RunProviderCheckpoint
    ) -> None:
        self.views.append((target, view))


class _UnusedRetryQueue:
    async def publish_retry(self, message: PendingRunMessage, delay_key: str) -> None:
        raise AssertionError("RunGuard skips must not publish retries")


class _StaticSelection:
    def __init__(self, matches: bool) -> None:
        self._matches = matches

    async def matches(self, run_id: UUID) -> bool:
        return self._matches


def _title_snapshot(
    *,
    origin_active: bool = True,
    pr_open: bool = True,
    head_sha: str = HEAD,
    pr_head_sha: str = HEAD,
    repository_enabled: bool = True,
    daily_budget_usd: Decimal = Decimal("0"),
    spent_today_usd: Decimal = Decimal("0"),
    trigger: str = "webhook",
    attempt: int = 0,
    provider: str = "github",
    pr_title: str = "[WIP] Add feature",
    ai_review_labeled: bool = False,
    skip_title_keywords: tuple[str, ...] = ("wip",),
) -> RunGuardSnapshot:
    return RunGuardSnapshot(
        run_id=RUN,
        workspace_id=uuid4(),
        state="queued",
        attempt=attempt,
        available_at=NOW,
        cancel_requested=False,
        head_sha=head_sha,
        pr_head_sha=pr_head_sha,
        pr_open=pr_open,
        repository_enabled=repository_enabled,
        origin_active=origin_active,
        daily_budget_usd=daily_budget_usd,
        spent_today_usd=spent_today_usd,
        engine="fast",
        prompt_version_id=uuid4(),
        rule_version_id=uuid4(),
        trigger=trigger,  # type: ignore[arg-type]
        provider=provider,
        pr_title=pr_title,
        ai_review_labeled=ai_review_labeled,
        skip_title_keywords=skip_title_keywords,
    )


def test_title_keyword_guard_precedence_and_exemptions() -> None:
    assert HandleReviewRun._guard(_title_snapshot(origin_active=False), True) == (
        "cancelled",
        "installation_unavailable",
        None,
    )
    assert HandleReviewRun._guard(_title_snapshot(pr_open=False), True) == (
        "cancelled",
        "pr_closed",
        None,
    )
    assert HandleReviewRun._guard(_title_snapshot(repository_enabled=False), True) == (
        "skipped",
        "repo_disabled",
        None,
    )
    assert HandleReviewRun._guard(_title_snapshot(), False) == (
        "skipped",
        "rule_not_matched",
        None,
    )
    # title_keyword_matched runs after rule_not_matched and before budget_paused.
    assert HandleReviewRun._guard(
        _title_snapshot(daily_budget_usd=Decimal("1.00"), spent_today_usd=Decimal("0.90")),
        True,
    ) == ("skipped", "title_keyword_matched", "wip")

    # Exemptions fall through to budget_paused (or None when budget allows).
    assert HandleReviewRun._guard(
        _title_snapshot(
            trigger="rerun",
            daily_budget_usd=Decimal("1.00"),
            spent_today_usd=Decimal("0.90"),
        ),
        True,
    ) == ("skipped", "budget_paused", None)
    assert (
        HandleReviewRun._guard(
            _title_snapshot(trigger="rerun"),
            True,
        )
        is None
    )
    assert (
        HandleReviewRun._guard(
            _title_snapshot(attempt=1),
            True,
        )
        is None
    )
    assert (
        HandleReviewRun._guard(
            _title_snapshot(provider="github", ai_review_labeled=True),
            True,
        )
        is None
    )
    # ai_review_labeled does NOT exempt GitLab or Bitbucket.
    assert HandleReviewRun._guard(
        _title_snapshot(provider="gitlab", ai_review_labeled=True),
        True,
    ) == ("skipped", "title_keyword_matched", "wip")
    assert HandleReviewRun._guard(
        _title_snapshot(provider="bitbucket", ai_review_labeled=True),
        True,
    ) == ("skipped", "title_keyword_matched", "wip")
    assert (
        HandleReviewRun._guard(
            _title_snapshot(skip_title_keywords=()),
            True,
        )
        is None
    )


def test_title_keyword_check_run_renders_exact_text_without_pr_title_leak() -> None:
    expected = (
        "В заголовке PR найдено слово `WIP` из настроек репозитория, ревью пропущено. "
        "Чтобы запустить ревью, уберите его из заголовка или перезапустите ревью в портале."
    )
    text = failure_reason("title_keyword_matched", "WIP")
    assert text == expected

    report = CheckRunReport(
        target=CheckRunTarget(17, "octo/a", HEAD, RUN),
        state="skipped",
        attempt=0,
        error_code="title_keyword_matched",
        error_detail="WIP",
    )
    view = check_run_view(report)
    assert view.status == "completed"
    assert view.conclusion == "skipped"
    assert view.summary == expected

    fallback = failure_reason("title_keyword_matched", None)
    assert "стоп-слово из настроек репозитория" in fallback


def test_handle_review_run_title_keyword_stores_keyword_not_pr_title_and_updates_check_run() -> (
    None
):
    class _Store(FakeStore):
        def __init__(self, run: FakeRun) -> None:
            super().__init__(run)
            self._title = "[WIP] Secret internal codename"
            self._keywords = ("wip",)

        async def lock_for_claim(self, run_id: UUID) -> RunGuardSnapshot | None:
            base = await super().lock_for_claim(run_id)
            assert base is not None
            return RunGuardSnapshot(
                **{
                    **vars(base),
                    "trigger": "webhook",
                    "provider": "github",
                    "pr_title": self._title,
                    "ai_review_labeled": False,
                    "skip_title_keywords": self._keywords,
                }
            )

        async def check_run_report(self, run_id: UUID) -> CheckRunReport | None:
            return CheckRunReport(
                target=CheckRunTarget(1, "octo/a", HEAD, run_id),
                state=self.run.state,
                attempt=self.run.attempt,
                error_code=self.run.error_code,
                error_detail=self.run.error_message,
            )

    run = FakeRun()
    store = _Store(run)
    check_runs = _TitleKeywordCheckRuns()
    pipeline_calls: list[ClaimedAttempt] = []

    async def pipeline(claimed: ClaimedAttempt) -> bool:
        pipeline_calls.append(claimed)
        return True

    handler = HandleReviewRun(
        uow_factory=lambda: FakeUow(store),
        pipeline=pipeline,
        retry_queue=_UnusedRetryQueue(),
        check_runs=check_runs,
        worker_id="w-1",
        selection=_StaticSelection(True),
        now=lambda: NOW,
    )
    outcome = asyncio.run(handler.execute(RUN))
    assert outcome is DeliveryOutcome.ACK
    assert pipeline_calls == []
    assert run.state == "skipped"
    assert run.error_code == "title_keyword_matched"
    assert run.error_message == "wip"
    assert len(check_runs.views) == 1
    assert check_runs.views[0][1].conclusion == "skipped"
    assert "Secret internal codename" not in check_runs.views[0][1].summary
    assert "`wip`" in check_runs.views[0][1].summary


def test_github_edited_dispatch_only_calls_reenter_skipped_and_never_t1_enqueue() -> None:
    pr_id = uuid4()

    @dataclass
    class _Projector:
        async def execute(
            self, event: PullRequestEvent | PullRequestLabelEvent
        ) -> PullRequestProjectionStatus:
            return PullRequestProjectionStatus.PROJECTED

    @dataclass
    class _Targets:
        async def for_pr(self, event: PullRequestEvent) -> ProjectedPullRequestTarget | None:
            return ProjectedPullRequestTarget(pr_id, HEAD)

        async def for_ci(self, event: Any) -> tuple[UUID, ...]:
            return ()

    @dataclass
    class _TargetUow:
        targets: _Targets = field(default_factory=_Targets)

        async def __aenter__(self) -> _TargetUow:
            return self

        async def __aexit__(self, *args: object) -> None:
            pass

        async def commit(self) -> None:
            pass

        async def rollback(self) -> None:
            pass

    @dataclass
    class _Enqueuer:
        enqueued: list[tuple[UUID, str]] = field(default_factory=list)
        reentered: list[tuple[UUID, str, int | None, str | None]] = field(default_factory=list)
        reenter_result: EnqueueResult | None = None

        async def execute(
            self,
            code_change_id: UUID,
            expected_head_sha: str,
            *,
            expected_installation_external_id: int,
            triggered_by: str | None | UnsetType = UNSET,
        ) -> EnqueueResult:
            self.enqueued.append((code_change_id, expected_head_sha))
            return EnqueueResult(EnqueueStatus.ENQUEUED, uuid4())

        async def reenter_skipped(
            self,
            code_change_id: UUID,
            expected_head_sha: str,
            *,
            expected_installation_external_id: int | None = None,
            expected_identity: WebhookRunIdentity | None = None,
            triggered_by: str | None = None,
        ) -> EnqueueResult | None:
            self.reentered.append(
                (code_change_id, expected_head_sha, expected_installation_external_id, triggered_by)
            )
            return self.reenter_result

    class _Resolver(GitHubInstallationResolver):
        async def find_github_installation_id(self, installation_external_id: int) -> UUID | None:
            return None

    class _Onboarding(InstallationOnboardingHandler):
        async def execute(self, *, provider_installation_id: UUID, event: Any) -> Any:
            return None

    enqueuer = _Enqueuer()
    trigger = TriggerFromDelivery(enqueuer=enqueuer, uow_factory=lambda: _TargetUow())
    dispatcher = GitHubInstallationDeliveryDispatcher(
        resolver=_Resolver(),
        onboarding=_Onboarding(),
        pull_request_projector=_Projector(),
        run_trigger=trigger,
    )
    edited_event = PullRequestEvent(
        installation_external_id=17,
        repository_external_id=101,
        action="edited",
        external_id=500,
        number=5,
        title="Clean title",
        description=None,
        author_login="alice",
        web_url="https://github.com/octo/a/pull/5",
        source_branch="feat",
        target_branch="main",
        base_sha="b" * 40,
        head_sha=HEAD,
        state=PullRequestState.OPEN,
        provider_updated_at=NOW,
        sender_login="editor-login",
    )

    async def scenario() -> None:
        res_none = await dispatcher.execute(
            GitHubDispatchEvent(delivery_id="d-1", value=edited_event)
        )
        assert res_none.status == InstallationDeliveryDispatchStatus.PROJECTED_PR
        assert enqueuer.enqueued == []
        assert len(enqueuer.reentered) == 1
        assert res_none.detail == "action=edited projected"

        rerun_id = uuid4()
        enqueuer.reenter_result = EnqueueResult(EnqueueStatus.ENQUEUED, rerun_id)
        res_rerun = await dispatcher.execute(
            GitHubDispatchEvent(delivery_id="d-2", value=edited_event)
        )
        assert res_rerun.status == InstallationDeliveryDispatchStatus.PROJECTED_PR
        assert enqueuer.enqueued == []
        assert enqueuer.reentered[-1] == (pr_id, HEAD, 17, "editor-login")
        assert res_rerun.detail is not None and f"run={rerun_id}" in res_rerun.detail

    asyncio.run(scenario())


def test_title_keyword_gitlab_and_bitbucket_actor_login_extraction() -> None:
    recorded_gl: list[GitLabMergeRequestCommand] = []

    class _GitLabHandler:
        async def execute(
            self, command: GitLabMergeRequestCommand
        ) -> GitLabMergeRequestHandlingResult:
            recorded_gl.append(command)
            raise AssertionError("stop after recording")

    receipt_gl = prepare_gitlab_receipt(
        connection_id=uuid4(),
        event_name="Merge Request Hook",
        payload_json=json.dumps(
            {
                "object_kind": "merge_request",
                "project": {"id": 123},
                "object_attributes": {"id": 456, "iid": 7, "action": "update"},
                "user": {"username": " gl-editor "},
            }
        ),
        webhook_id="gl-1",
    )
    with pytest.raises(AssertionError, match="stop after recording"):
        asyncio.run(GitLabWebhookDispatchAdapter(_GitLabHandler()).execute(receipt_gl))
    assert recorded_gl[0].actor_login == "gl-editor"

    recorded_bb: list[BitbucketPullRequestCommand] = []

    class _BitbucketHandler:
        async def execute(self, command: BitbucketPullRequestCommand) -> BitbucketProjectionOutcome:
            recorded_bb.append(command)
            return BitbucketProjectionOutcome(
                ProjectedBitbucketPullRequest(uuid4(), 12, HEAD, "open", False, False),
                None,
            )

        async def pull_request(
            self,
            installation_id: UUID,
            repository_id: UUID,
            repository_uuid: UUID,
            number: int,
            binding_generation: int,
            webhook_generation: int,
        ) -> EnqueueResult | None:
            raise AssertionError("command handler path should be used")

        async def push(self, *args: Any, **kwargs: Any) -> tuple[EnqueueResult, ...]:
            return ()

    receipt_bb = WebhookReceipt(
        delivery_id="bb-1",
        event_name="pullrequest:updated",
        payload_json=json.dumps(
            {
                "repository": {"uuid": "{" + str(uuid4()) + "}"},
                "pullrequest": {"id": 9},
                "actor": {"nickname": "bb-editor", "display_name": "Bitbucket Editor"},
            }
        ),
        provider="bitbucket",
        origin_provider_installation_id=uuid4(),
        origin_repository_id=uuid4(),
        origin_binding_generation=1,
        origin_webhook_generation=1,
        received_at=datetime.now(UTC),
    )
    res_bb = asyncio.run(BitbucketWebhookDispatchAdapter(_BitbucketHandler()).execute(receipt_bb))
    assert res_bb.status == InstallationDeliveryDispatchStatus.PROJECTED_PR
    assert recorded_bb[0].actor_login == "bb-editor"

    recorded_bb.clear()
    receipt_bb_display_only = WebhookReceipt(
        delivery_id="bb-2",
        event_name="pullrequest:updated",
        payload_json=json.dumps(
            {
                "repository": {"uuid": "{" + str(uuid4()) + "}"},
                "pullrequest": {"id": 9},
                "actor": {"display_name": "Bitbucket Editor Only"},
            }
        ),
        provider="bitbucket",
        origin_provider_installation_id=uuid4(),
        origin_repository_id=uuid4(),
        origin_binding_generation=1,
        origin_webhook_generation=1,
        received_at=datetime.now(UTC),
    )
    res_bb_display = asyncio.run(
        BitbucketWebhookDispatchAdapter(_BitbucketHandler()).execute(receipt_bb_display_only)
    )
    assert res_bb_display.status == InstallationDeliveryDispatchStatus.PROJECTED_PR
    assert recorded_bb[0].actor_login is None


def test_title_keyword_skips_before_reading_rate_limit_counters() -> None:
    from app.modules.reviews.application.pr_limits import RateLimitWindowCounts

    note_calls: list[UUID] = []

    class _TitleKeywordStore(FakeStore):
        async def lock_for_claim(self, run_id: UUID) -> RunGuardSnapshot | None:
            base = await super().lock_for_claim(run_id)
            assert base is not None
            return RunGuardSnapshot(
                **{
                    **base.__dict__,
                    "provider": "gitlab",
                    "pr_title": "[WIP] huge burst",
                    "skip_title_keywords": ("WIP",),
                }
            )

    class _SkipNotes:
        async def notify_title_keyword_skip(self, run_id: UUID) -> None:
            note_calls.append(run_id)
            raise RuntimeError("provider temporarily down")

    store = _TitleKeywordStore(
        run=FakeRun(
            state="queued",
            rate_limit_counts=RateLimitWindowCounts(pr_1h=999, repo_1h=999, ws_1h=999),
        )
    )
    handler = HandleReviewRun(
        uow_factory=lambda: FakeUow(store),
        pipeline=lambda claimed: asyncio.sleep(0, result=True),
        retry_queue=_UnusedRetryQueue(),
        check_runs=_TitleKeywordCheckRuns(),
        provider_notifiers=ProviderStatusNotifiers(gitlab_skip_notes=_SkipNotes()),
        worker_id="w1",
        selection=_StaticSelection(True),
        now=lambda: NOW,
    )
    outcome = asyncio.run(handler.execute(RUN))
    assert outcome is DeliveryOutcome.ACK
    assert store.run.rate_limit_checks == 0
    assert note_calls == [RUN]
    assert store.run.state == "skipped"
    assert store.run.error_code == "title_keyword_matched"
    assert store.run.error_message == "WIP"
