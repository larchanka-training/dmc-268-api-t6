"""Shared fixtures and fakes for #447 title-keyword PostgreSQL integration tests."""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.integrations.webhooks.application.github_installation_dispatch import (
    GitHubInstallationResolver,
    InstallationOnboardingHandler,
)
from app.modules.repositories.application.onboard_repository import OnboardingResult
from app.modules.reviews.application.check_runs import (
    CheckRunTarget,
    CheckRunView,
    RunProviderCheckpoint,
)
from app.modules.reviews.application.determine_ci_eligibility import (
    CiEligibility,
    EligibilityReason,
)
from app.modules.reviews.application.try_enqueue_webhook_run import (
    PendingRunMessage,
    RunPublicationKind,
)
from app.modules.reviews.infrastructure.webhook_runs import (
    SqlAlchemyWebhookRunUnitOfWork,
)
from tests.portal_postgres import (
    PR_NEW,
    REPO_A,
    RUN_ATTEMPTED,
    Env,
    portal_schema,
)


@pytest.fixture
def title_keyword_env() -> Iterator[Env]:
    database_url = os.environ.get("TEST_DATABASE_URL")
    if database_url is None:
        pytest.skip("set TEST_DATABASE_URL to run PostgreSQL integration tests")
    with portal_schema(database_url, None) as schema:
        yield schema


@dataclass
class _CheckRuns:
    views: list[tuple[CheckRunTarget, CheckRunView]] = field(default_factory=list)

    async def upsert(
        self, target: CheckRunTarget, view: CheckRunView, *, checkpoint: RunProviderCheckpoint
    ) -> None:
        self.views.append((target, view))


class _UnusedRetryQueue:
    async def publish_retry(self, message: PendingRunMessage, delay_key: str) -> None:
        raise AssertionError("RunGuard skips must not schedule retries")


@dataclass
class _RecordingPublisher:
    messages: list[PendingRunMessage] = field(default_factory=list)

    async def publish_confirmed(
        self, message: PendingRunMessage, *, kind: RunPublicationKind = RunPublicationKind.QUEUED
    ) -> None:
        self.messages.append(message)


class _RejectWebhookEligibility:
    async def execute(
        self,
        code_change_id: UUID,
        expected_head_sha: str,
        *,
        expected_installation_external_id: int | None = None,
    ) -> CiEligibility:
        return CiEligibility(
            False,
            EligibilityReason.WAITING_FOR_CI,
            head_sha=expected_head_sha,
            detail="unexpected T1 call",
        )


class _AllowLabelEligibility:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def execute(
        self,
        code_change_id: UUID,
        expected_head_sha: str,
        *,
        expected_installation_external_id: int | None = None,
    ) -> CiEligibility:
        async with SqlAlchemyWebhookRunUnitOfWork(self._sessions) as uow:
            candidate = await uow.runs.lock_candidate(code_change_id)
            assert not hasattr(candidate, "value")
            return CiEligibility(
                True,
                EligibilityReason.ELIGIBLE,
                head_sha=expected_head_sha,
                candidate=candidate.ci,
            )


class _DummyResolver(GitHubInstallationResolver):
    async def find_github_installation_id(self, installation_external_id: int) -> UUID | None:
        return None


class _DummyOnboarding(InstallationOnboardingHandler):
    async def execute(
        self, *, provider_installation_id: UUID, event: object
    ) -> tuple[OnboardingResult, ...]:
        return ()


class _NoopProjectionLock:
    def hold(self, event: object) -> _NoopProjectionLock:
        return self

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *args: object) -> None:
        return None


async def _prepare_github_pr(
    sessions: async_sessionmaker[AsyncSession],
    *,
    keywords: list[str],
    title: str,
    ai_review_labeled: bool = False,
    trigger: str = "webhook",
    run_state: str = "queued",
    attempt: int = 0,
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    async with sessions.begin() as session:
        await session.execute(
            text(
                "UPDATE repositories SET enabled=true, installation_available=true, "
                "skip_title_keywords=:keywords WHERE id=:repo"
            ),
            {"keywords": keywords, "repo": REPO_A},
        )
        await session.execute(
            text(
                "UPDATE code_changes SET state='open', title=:title, "
                "ai_review_labeled=:labeled WHERE id=:pr"
            ),
            {"title": title, "labeled": ai_review_labeled, "pr": PR_NEW},
        )
        await session.execute(
            text(
                "UPDATE runs SET state=:state, trigger=:trigger, attempt=:attempt, "
                "error_code=:error_code, error_message=:error_message WHERE id=:run"
            ),
            {
                "state": run_state,
                "trigger": trigger,
                "attempt": attempt,
                "error_code": error_code,
                "error_message": error_message,
                "run": RUN_ATTEMPTED,
            },
        )
