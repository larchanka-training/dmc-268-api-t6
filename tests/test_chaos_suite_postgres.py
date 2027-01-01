"""Chaos failure and recovery suite on live PostgreSQL and RabbitMQ (#307 Ch.1).

Every scenario starts from a real signed ``POST /webhooks/github`` delivery -> ``replay_pending``
-> real RabbitMQ -> real ``run_worker`` (with queues declared before worker start per #709) ->
async fake LLM / fake GitHub. Assertions verify PIPELINE_SPEC §1 (T9–T18), §4.2, §5.1, §5.2,
and §6 invariants (terminal state, attempt, error_code set, run count, POST count, check-run).

Opt-in: ``TEST_DATABASE_URL`` (disposable PostgreSQL) and ``TEST_RABBITMQ_URL`` (disposable
RabbitMQ: the review topology is deleted around every case); in CI ``RABBITMQ_URL``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.bootstrap.reviews_api import ReviewsApiResources
from app.modules.integrations.webhooks.infrastructure.github_installation_tree_provider import (
    StaticGitHubInstallationAccessTokenProvider,
)
from app.modules.reviews.application import publish_run_review as publish_run_review_mod
from app.modules.reviews.application.queue_messages import ReviewPublishPointer
from app.modules.reviews.application.reconcile_runs import ReconcileRuns
from app.modules.reviews.application.run_failures import RetryDelays
from app.modules.reviews.infrastructure.amqp import AmqpChannels, amqp_channels
from app.modules.reviews.infrastructure.run_lifecycle_store import (
    SqlAlchemyRunLifecycleUnitOfWork,
)
from app.worker import WorkerSettings, run_worker
from tests.rules_md_e2e import (
    APP_ID,
    HEAD,
    PLAIN_RULES,
    REPO,
    FakeGitHub,
    FakeLlm,
    Seed,
    Stack,
    _completed_check_run,
    _deliver,
    _github,
    _pull_request,
    _reset,
    _settled,
)
from tests.worker_queue_postgres import (
    _APP_PEM,
    LLM_ENV,
    SHORT_DELAYS,
    _reset_topology,
    run_state,
    tools,
)

pytest_plugins = ("tests.rules_md_e2e",)
pytestmark = [pytest.mark.integration, pytest.mark.chaos]

_LLM_TIMEOUT_ERROR_CODES = frozenset({"llm_timeout", "llm_unavailable", "verification_unavailable"})
_STALE_HEAD = "1" * 40
_REVIEWS_PAGE_SIZE = 100

PostHook = Callable[[httpx.Request, dict[str, Any]], Awaitable[httpx.Response | None]]
SimpleHook = Callable[[httpx.Request], Awaitable[httpx.Response | None]]


class _ChaosGitHub:
    """Async httpx transport wrapper over ``FakeGitHub`` with pagination and fault injection."""

    def __init__(
        self,
        base: FakeGitHub,
        *,
        existing_reviews: list[dict[str, Any]] | None = None,
        on_post_review: PostHook | None = None,
        on_get_reviews: SimpleHook | None = None,
        on_get_review_comments: SimpleHook | None = None,
    ) -> None:
        self._base = base
        self.base = base
        self.existing_reviews: list[dict[str, Any]] = list(existing_reviews or [])
        self.on_post_review = on_post_review
        self.on_get_reviews = on_get_reviews
        self.on_get_review_comments = on_get_review_comments
        self.post_review_count = 0
        self.reviews: list[dict[str, Any]] = base.reviews
        self.check_runs: list[dict[str, Any]] = base.check_runs
        self.files: list[dict[str, Any]] = base.files
        self.unexpected: list[str] = base.unexpected
        self._next_review_id = 501 + len(self.existing_reviews)

    def accept_review(
        self, body: dict[str, Any], *, review_id: int | None = None
    ) -> dict[str, Any]:
        assigned_id = review_id if review_id is not None else self._next_review_id
        if review_id is None:
            self._next_review_id += 1
        record = {
            "id": assigned_id,
            "commit_id": body.get("commit_id"),
            "body": body.get("body", ""),
            "user": {"login": "reviewer[bot]"},
        }
        self.reviews.append(record)
        self.existing_reviews.append(record)
        return record

    def paginated_reviews_response(self, request: httpx.Request) -> httpx.Response:
        page = int(request.url.params.get("page", "1"))
        per_page = int(request.url.params.get("per_page", str(_REVIEWS_PAGE_SIZE)))
        start = (page - 1) * per_page
        end = start + per_page
        items = self.existing_reviews[start:end]
        headers: dict[str, str] = {}
        if end < len(self.existing_reviews):
            next_url = (
                f"https://api.github.test{REPO}/pulls/7/reviews?page={page + 1}&per_page={per_page}"
            )
            headers["Link"] = f'<{next_url}>; rel="next"'
        return httpx.Response(200, json=items, headers=headers)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        if path == f"{REPO}/pulls/7/reviews" and method == "GET":
            if self.on_get_reviews is not None:
                override = await self.on_get_reviews(request)
                if override is not None:
                    return override
            return self.paginated_reviews_response(request)
        if path == f"{REPO}/pulls/7/reviews" and method == "POST":
            self.post_review_count += 1
            body: dict[str, Any] = json.loads(request.content)
            if self.on_post_review is not None:
                override = await self.on_post_review(request, body)
                if override is not None:
                    return override
            record = self.accept_review(body)
            return httpx.Response(201, json={"id": record["id"]})
        if path.startswith(f"{REPO}/pulls/7/reviews/") and path.endswith("/comments"):
            if self.on_get_review_comments is not None:
                override = await self.on_get_review_comments(request)
                if override is not None:
                    return override
            return httpx.Response(200, json=[{"id": 9001}])
        return self._base(request)


def _worker_settings(stack: Stack, *, worker_id: str = "chaos-worker") -> WorkerSettings:
    return WorkerSettings.from_environment(
        {
            "DATABASE_URL": f"{stack.database_url}?options=-csearch_path%3D{stack.schema}",
            "RABBITMQ_URL": stack.rabbitmq_url,
            "WORKER_ID": worker_id,
            "GITHUB_APP_ID": str(APP_ID),
            "GITHUB_APP_PRIVATE_KEY": _APP_PEM,
            "GITHUB_API_URL": "https://api.github.test",
            **LLM_ENV,
        }
    )


def _short_publish_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        publish_run_review_mod,
        "PUBLISH_RETRY_PAUSES",
        (timedelta(milliseconds=10),) * 3,
    )


async def _enqueue_via_signed_webhook(
    stack: Stack,
    github: _ChaosGitHub,
    channels: AmqpChannels,
    *,
    engine: AsyncEngine,
    factory: async_sessionmaker[AsyncSession],
) -> UUID:
    """Deliver a real signed webhook and project it into one queued Run on RabbitMQ."""
    async with httpx.AsyncClient(
        base_url="https://api.github.test", transport=httpx.MockTransport(github.handle)
    ) as client:
        resources = ReviewsApiResources(engine, factory)
        receiver = resources.github_delivery_receiver(
            client=client,
            token_provider=StaticGitHubInstallationAccessTokenProvider("ghs_t307_chaos"),
            bot_login="reviewer[bot]",
            run_publisher=channels.publisher,
            app_id=APP_ID,
        )
        await _deliver(
            resources,
            {
                "action": "labeled",
                "number": 7,
                "installation": {"id": 17},
                "repository": {"id": 101, "full_name": "octo/repo"},
                "sender": {"type": "User"},
                "label": {"name": "ai-review"},
                "pull_request": _pull_request(github.files),
            },
        )
        await receiver.replay_pending()
    async with factory() as session:
        rows = [
            tuple(row)
            for row in await session.execute(
                text("SELECT id, state, trigger, message_published_at IS NOT NULL FROM runs")
            )
        ]
    assert [row[1:] for row in rows] == [("queued", "webhook", True)], rows
    run_id: UUID = rows[0][0]
    return run_id


def _new_engine_and_factory(stack: Stack) -> tuple[AsyncEngine, async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        stack.database_url,
        connect_args={"options": f"-csearch_path={stack.schema}"},
        poolclass=NullPool,
    )
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _run_count(factory: async_sessionmaker[AsyncSession]) -> int:
    async with factory() as session:
        count = await session.scalar(text("SELECT count(*) FROM runs"))
    return int(count or 0)


async def _wait_for_condition(
    factory: async_sessionmaker[AsyncSession],
    query: str,
    params: dict[str, Any],
    predicate: Callable[[tuple[Any, ...] | None], bool],
    worker: asyncio.Task[None],
    *,
    timeout: float = 30.0,
) -> tuple[Any, ...]:
    deadline = asyncio.get_running_loop().time() + timeout
    last: tuple[Any, ...] | None = None
    while True:
        if worker.done():
            worker.result()
            raise AssertionError("worker exited before condition was met")
        async with factory() as session:
            row = (await session.execute(text(query), params)).one_or_none()
            last = tuple(row) if row is not None else None
        if predicate(last):
            assert last is not None
            return last
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"condition timed out; last row={last}")
        await asyncio.sleep(0.05)


async def _expire_lease(factory: async_sessionmaker[AsyncSession], run_id: UUID) -> None:
    async with factory() as session, session.begin():
        await session.execute(
            text("UPDATE runs SET lease_until = now() - interval '1 second' WHERE id = :id"),
            {"id": run_id},
        )


def _make_async_llm(
    sync_llm: FakeLlm,
) -> Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]:
    async def handle(request: httpx.Request) -> httpx.Response:
        return sync_llm(request)

    return handle


def _old_unrelated_reviews(count: int) -> list[dict[str, Any]]:
    return [
        {
            "id": 100 + idx,
            "commit_id": _STALE_HEAD,
            "body": f"Older unrelated review #{idx}",
            "user": {"login": "other-reviewer"},
        }
        for idx in range(count)
    ]


# ---------------------------------------------------------------------------
# AC 1: LLM timeout on every call
# ---------------------------------------------------------------------------


def test_chaos_llm_timeout_exhausts_attempts_without_posting_review(stack: Stack) -> None:
    """Timeout on every LLM call ends failed in §5.1 set with 0 posted reviews and 1 Run."""
    _reset(stack, Seed.V4)

    async def timeout_llm(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated LLM timeout", request=request)

    async def scenario() -> tuple[tuple[Any, ...], int, int, list[tuple[str, Any, Any]]]:
        engine, factory = _new_engine_and_factory(stack)
        github = _ChaosGitHub(_github(PLAIN_RULES))
        settings = _worker_settings(stack)
        try:
            async with amqp_channels(stack.rabbitmq_url, SHORT_DELAYS) as channels:
                run_id = await _enqueue_via_signed_webhook(
                    stack, github, channels, engine=engine, factory=factory
                )
                worker = asyncio.create_task(
                    run_worker(
                        settings,
                        delays=SHORT_DELAYS,
                        github_transport=httpx.MockTransport(github.handle),
                        llm_transport=httpx.MockTransport(timeout_llm),
                    )
                )
                try:
                    settled = await _settled(factory, run_id, worker, timeout=60)
                    await _completed_check_run(github.base)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
            return (
                settled,
                github.post_review_count,
                await _run_count(factory),
                await tools(factory, run_id),
            )
        finally:
            await engine.dispose()

    try:
        settled, post_count, run_count, actions = asyncio.run(scenario())
    finally:
        asyncio.run(_reset_topology(stack.rabbitmq_url))

    state, attempt, error_code = settled
    assert state == "failed"
    assert attempt == 3
    assert error_code in _LLM_TIMEOUT_ERROR_CODES
    assert post_count == 0
    assert run_count == 1
    assert any(tool == "llm.call" for tool, _, _ in actions)


# ---------------------------------------------------------------------------
# AC 2: LLM 429 with Retry-After <= 30s, > 30s, and absent; recovery variant
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("retry_after", [None, "1", "180"])
def test_chaos_llm_429_schedules_rate_limit_retry_queue(
    stack: Stack, retry_after: str | None
) -> None:
    """429 from LLM schedules retry >= 2m (and >= Retry-After) without posting a review."""
    _reset(stack, Seed.V4)
    real_delays = RetryDelays()

    async def rate_limited_llm(request: httpx.Request) -> httpx.Response:
        del request
        headers = {"Retry-After": retry_after} if retry_after is not None else {}
        return httpx.Response(
            429,
            json={"error": {"code": "rate_limit", "message": "too many requests"}},
            headers=headers,
        )

    async def scenario() -> tuple[datetime, tuple[Any, ...], int, list[tuple[str, Any, Any]]]:
        engine, factory = _new_engine_and_factory(stack)
        github = _ChaosGitHub(_github(PLAIN_RULES))
        settings = _worker_settings(stack)
        try:
            async with amqp_channels(stack.rabbitmq_url, real_delays) as channels:
                run_id = await _enqueue_via_signed_webhook(
                    stack, github, channels, engine=engine, factory=factory
                )
                before = datetime.now(UTC)
                worker = asyncio.create_task(
                    run_worker(
                        settings,
                        delays=real_delays,
                        github_transport=httpx.MockTransport(github.handle),
                        llm_transport=httpx.MockTransport(rate_limited_llm),
                    )
                )
                try:
                    row = await _wait_for_condition(
                        factory,
                        "SELECT state, attempt, error_code, available_at FROM runs WHERE id = :id",
                        {"id": run_id},
                        lambda r: r is not None and r[0] == "queued" and r[1] == 1,
                        worker,
                        timeout=30,
                    )
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
            return before, row, github.post_review_count, await tools(factory, run_id)
        finally:
            await engine.dispose()

    try:
        before, row, post_count, actions = asyncio.run(scenario())
    finally:
        asyncio.run(_reset_topology(stack.rabbitmq_url))

    _state, attempt, _error_code, available_at = row
    assert attempt == 1
    assert post_count == 0
    assert any(tool == "llm.call" for tool, _, _ in actions)
    min_wait = timedelta(minutes=2)
    if retry_after is not None:
        min_wait = max(min_wait, timedelta(seconds=int(retry_after)))
    assert available_at >= before + min_wait - timedelta(seconds=5)


def test_chaos_llm_429_recovers_on_next_attempt_with_exactly_one_review(stack: Stack) -> None:
    """429 on attempt 1 retries and succeeds on attempt 2 with exactly one posted review."""
    _reset(stack, Seed.V4)

    async def scenario() -> tuple[tuple[Any, ...], int, int]:
        engine, factory = _new_engine_and_factory(stack)
        github = _ChaosGitHub(_github(PLAIN_RULES))
        settings = _worker_settings(stack)
        healthy_llm = FakeLlm()
        run_id_box: list[UUID] = []

        async def llm_429_then_ok(request: httpx.Request) -> httpx.Response:
            async with factory() as session:
                current_attempt = await session.scalar(
                    text("SELECT attempt FROM runs WHERE id = :id"),
                    {"id": run_id_box[0]},
                )
            if current_attempt == 1:
                # Omit Retry-After so SHORT_DELAYS.medium (300 ms) satisfies available_at.
                return httpx.Response(
                    429,
                    json={"error": {"code": "rate_limit", "message": "try again"}},
                )
            return healthy_llm(request)

        try:
            async with amqp_channels(stack.rabbitmq_url, SHORT_DELAYS) as channels:
                run_id = await _enqueue_via_signed_webhook(
                    stack, github, channels, engine=engine, factory=factory
                )
                run_id_box.append(run_id)
                worker = asyncio.create_task(
                    run_worker(
                        settings,
                        delays=SHORT_DELAYS,
                        github_transport=httpx.MockTransport(github.handle),
                        llm_transport=httpx.MockTransport(llm_429_then_ok),
                    )
                )
                try:
                    settled = await _settled(factory, run_id, worker, timeout=60)
                    await _completed_check_run(github.base)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
            return settled, github.post_review_count, len(github.reviews)
        finally:
            await engine.dispose()

    try:
        settled, post_count, review_count = asyncio.run(scenario())
    finally:
        asyncio.run(_reset_topology(stack.rabbitmq_url))

    assert settled[0] == "succeeded"
    assert post_count == 1
    assert review_count == 1


# ---------------------------------------------------------------------------
# AC 3: Worker crash in publishing after POST -> T17 recovery, no 2nd POST
# ---------------------------------------------------------------------------


def test_chaos_worker_crash_in_publishing_after_post_recovers_via_t17_without_duplicate_post(
    stack: Stack,
) -> None:
    """Crash after POST before DB commit is recovered by T17 finding its own review (1 POST)."""
    _reset(stack, Seed.V4)

    async def scenario() -> tuple[tuple[Any, ...], int, int, int, list[tuple[str, Any, Any]]]:
        engine, factory = _new_engine_and_factory(stack)
        reached_comments = asyncio.Event()
        hang_comments = True

        async def hang_after_post(_request: httpx.Request) -> httpx.Response | None:
            if hang_comments:
                reached_comments.set()
                await asyncio.Event().wait()
            return None

        github = _ChaosGitHub(_github(PLAIN_RULES), on_get_review_comments=hang_after_post)
        settings1 = _worker_settings(stack, worker_id="chaos-t17-w1")
        settings2 = _worker_settings(stack, worker_id="chaos-t17-w2")
        llm = _make_async_llm(FakeLlm())
        try:
            async with amqp_channels(stack.rabbitmq_url, SHORT_DELAYS) as channels:
                run_id = await _enqueue_via_signed_webhook(
                    stack, github, channels, engine=engine, factory=factory
                )
                worker1 = asyncio.create_task(
                    run_worker(
                        settings1,
                        delays=SHORT_DELAYS,
                        github_transport=httpx.MockTransport(github.handle),
                        llm_transport=httpx.MockTransport(llm),
                    )
                )
                try:
                    await asyncio.wait_for(reached_comments.wait(), timeout=30)
                finally:
                    worker1.cancel()
                    await asyncio.gather(worker1, return_exceptions=True)

                mid_state = await run_state(factory, run_id)
                assert mid_state[0] == "publishing"
                assert github.post_review_count == 1

                await _expire_lease(factory, run_id)
                republished = await ReconcileRuns(
                    uow_factory=partial(SqlAlchemyRunLifecycleUnitOfWork, factory),
                    run_publisher=channels.publisher,
                    review_queue=channels.publisher,
                ).execute()

                hang_comments = False
                worker2 = asyncio.create_task(
                    run_worker(
                        settings2,
                        delays=SHORT_DELAYS,
                        github_transport=httpx.MockTransport(github.handle),
                        llm_transport=httpx.MockTransport(llm),
                    )
                )
                try:
                    settled = await _settled(factory, run_id, worker2, timeout=30)
                    await _completed_check_run(github.base)
                finally:
                    worker2.cancel()
                    await asyncio.gather(worker2, return_exceptions=True)

            return (
                settled,
                republished,
                github.post_review_count,
                len(github.reviews),
                await tools(factory, run_id),
            )
        finally:
            await engine.dispose()

    try:
        settled, republished, post_count, review_count, actions = asyncio.run(scenario())
    finally:
        asyncio.run(_reset_topology(stack.rabbitmq_url))

    assert republished == 1
    assert settled[0] == "succeeded"
    assert post_count == 1
    assert review_count == 1
    assert any(tool == "github.publish_review" for tool, _, _ in actions)


# ---------------------------------------------------------------------------
# AC 4: Worker crashes on all 3 attempts -> T13 failed(lease_expired)
# ---------------------------------------------------------------------------


def test_chaos_worker_crashes_all_three_attempts_ends_lease_expired_t13(stack: Stack) -> None:
    """Three crashes mid-run end in failed(lease_expired), 0 reviews, and closed check-run."""
    _reset(stack, Seed.V4)

    async def scenario() -> tuple[tuple[Any, ...], int, int]:
        engine, factory = _new_engine_and_factory(stack)
        github = _ChaosGitHub(_github(PLAIN_RULES))
        try:
            async with amqp_channels(stack.rabbitmq_url, SHORT_DELAYS) as channels:
                run_id = await _enqueue_via_signed_webhook(
                    stack, github, channels, engine=engine, factory=factory
                )
                for expected_attempt in (1, 2, 3):
                    llm_started = asyncio.Event()

                    async def hanging_llm(
                        _request: httpx.Request, *, started: asyncio.Event = llm_started
                    ) -> httpx.Response:
                        started.set()
                        await asyncio.Event().wait()
                        raise AssertionError("unreachable")

                    worker = asyncio.create_task(
                        run_worker(
                            _worker_settings(stack, worker_id=f"chaos-t13-w{expected_attempt}"),
                            delays=SHORT_DELAYS,
                            github_transport=httpx.MockTransport(github.handle),
                            llm_transport=httpx.MockTransport(hanging_llm),
                        )
                    )
                    try:
                        await asyncio.wait_for(llm_started.wait(), timeout=30)
                        current = await run_state(factory, run_id)
                        assert current[:2] == ("running", expected_attempt)
                    finally:
                        worker.cancel()
                        await asyncio.gather(worker, return_exceptions=True)

                    await _expire_lease(factory, run_id)
                    republished = await ReconcileRuns(
                        uow_factory=partial(SqlAlchemyRunLifecycleUnitOfWork, factory),
                        run_publisher=channels.publisher,
                        review_queue=channels.publisher,
                    ).execute()
                    assert republished == 1

                after_t13 = await run_state(factory, run_id)
                assert after_t13 == ("failed", 3, "lease_expired")

                # Start a healthy worker briefly so RunGuard closes the check-run (T13).
                guard_worker = asyncio.create_task(
                    run_worker(
                        _worker_settings(stack, worker_id="chaos-t13-guard"),
                        delays=SHORT_DELAYS,
                        github_transport=httpx.MockTransport(github.handle),
                        llm_transport=httpx.MockTransport(_make_async_llm(FakeLlm())),
                    )
                )
                try:
                    await _completed_check_run(github.base)
                finally:
                    guard_worker.cancel()
                    await asyncio.gather(guard_worker, return_exceptions=True)

            return after_t13, github.post_review_count, await _run_count(factory)
        finally:
            await engine.dispose()

    try:
        settled, post_count, run_count = asyncio.run(scenario())
    finally:
        asyncio.run(_reset_topology(stack.rabbitmq_url))

    assert settled == ("failed", 3, "lease_expired")
    assert post_count == 0
    assert run_count == 1


# ---------------------------------------------------------------------------
# AC 5: Publication network failures, pagination >100, and exhaustion
# ---------------------------------------------------------------------------


def test_chaos_publish_pre_send_connect_error_retries_safely_with_one_review(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pre-send ConnectError retries cleanly and publishes exactly one accepted review."""
    _reset(stack, Seed.V4)
    _short_publish_retries(monkeypatch)
    attempts = 0

    async def fail_first_connect(
        request: httpx.Request, _body: dict[str, Any]
    ) -> httpx.Response | None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("refused before send", request=request)
        return None

    async def scenario() -> tuple[tuple[Any, ...], int, int, list[tuple[str, Any, Any]]]:
        engine, factory = _new_engine_and_factory(stack)
        github = _ChaosGitHub(_github(PLAIN_RULES), on_post_review=fail_first_connect)
        try:
            async with amqp_channels(stack.rabbitmq_url, SHORT_DELAYS) as channels:
                run_id = await _enqueue_via_signed_webhook(
                    stack, github, channels, engine=engine, factory=factory
                )
                worker = asyncio.create_task(
                    run_worker(
                        _worker_settings(stack),
                        delays=SHORT_DELAYS,
                        github_transport=httpx.MockTransport(github.handle),
                        llm_transport=httpx.MockTransport(_make_async_llm(FakeLlm())),
                    )
                )
                try:
                    settled = await _settled(factory, run_id, worker, timeout=30)
                    await _completed_check_run(github.base)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
            return (
                settled,
                github.post_review_count,
                len(github.reviews),
                await tools(factory, run_id),
            )
        finally:
            await engine.dispose()

    try:
        settled, post_count, review_count, actions = asyncio.run(scenario())
    finally:
        asyncio.run(_reset_topology(stack.rabbitmq_url))

    assert settled[0] == "succeeded"
    assert post_count == 2
    assert review_count == 1
    assert sum(1 for tool, _, _ in actions if tool == "github.publish_review") >= 2


def test_chaos_publish_post_send_timeout_finds_own_review_without_duplicate_post(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Timeout after GitHub accepted POST recovers via GET /reviews with 1 POST total."""
    _reset(stack, Seed.V4)
    _short_publish_retries(monkeypatch)
    accepted_once = False

    async def scenario() -> tuple[tuple[Any, ...], int, int]:
        nonlocal accepted_once
        engine, factory = _new_engine_and_factory(stack)

        async def accept_then_timeout(
            request: httpx.Request, body: dict[str, Any]
        ) -> httpx.Response | None:
            nonlocal accepted_once
            if not accepted_once:
                accepted_once = True
                github.accept_review(body)
                raise httpx.ReadTimeout("timeout after accept", request=request)
            return None

        github = _ChaosGitHub(_github(PLAIN_RULES), on_post_review=accept_then_timeout)
        try:
            async with amqp_channels(stack.rabbitmq_url, SHORT_DELAYS) as channels:
                run_id = await _enqueue_via_signed_webhook(
                    stack, github, channels, engine=engine, factory=factory
                )
                worker = asyncio.create_task(
                    run_worker(
                        _worker_settings(stack),
                        delays=SHORT_DELAYS,
                        github_transport=httpx.MockTransport(github.handle),
                        llm_transport=httpx.MockTransport(_make_async_llm(FakeLlm())),
                    )
                )
                try:
                    settled = await _settled(factory, run_id, worker, timeout=30)
                    await _completed_check_run(github.base)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
            return settled, github.post_review_count, len(github.reviews)
        finally:
            await engine.dispose()

    try:
        settled, post_count, review_count = asyncio.run(scenario())
    finally:
        asyncio.run(_reset_topology(stack.rabbitmq_url))

    assert settled[0] == "succeeded"
    assert post_count == 1
    assert review_count == 1


@pytest.mark.xfail(
    strict=True,
    reason="#731: _find reads only page 1 (per_page=100) and misses review on page 2",
)
def test_chaos_publish_timeout_with_over_100_reviews_paginates_without_duplicate(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retry after post-send timeout must paginate past 100 reviews and avoid a 2nd POST."""
    _reset(stack, Seed.V4)
    _short_publish_retries(monkeypatch)
    accepted_once = False

    async def scenario() -> tuple[tuple[Any, ...], int]:
        nonlocal accepted_once
        engine, factory = _new_engine_and_factory(stack)

        async def accept_then_timeout(
            request: httpx.Request, body: dict[str, Any]
        ) -> httpx.Response | None:
            nonlocal accepted_once
            if not accepted_once:
                accepted_once = True
                github.accept_review(body)
                raise httpx.ReadTimeout("timeout after accept on page 2", request=request)
            return None

        github = _ChaosGitHub(
            _github(PLAIN_RULES),
            existing_reviews=_old_unrelated_reviews(100),
            on_post_review=accept_then_timeout,
        )
        try:
            async with amqp_channels(stack.rabbitmq_url, SHORT_DELAYS) as channels:
                run_id = await _enqueue_via_signed_webhook(
                    stack, github, channels, engine=engine, factory=factory
                )
                worker = asyncio.create_task(
                    run_worker(
                        _worker_settings(stack),
                        delays=SHORT_DELAYS,
                        github_transport=httpx.MockTransport(github.handle),
                        llm_transport=httpx.MockTransport(_make_async_llm(FakeLlm())),
                    )
                )
                try:
                    settled = await _settled(factory, run_id, worker, timeout=30)
                    await _completed_check_run(github.base)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
            return settled, github.post_review_count
        finally:
            await engine.dispose()

    try:
        settled, post_count = asyncio.run(scenario())
    finally:
        asyncio.run(_reset_topology(stack.rabbitmq_url))

    assert settled[0] == "succeeded"
    assert post_count == 1


def test_chaos_publish_budget_exhaustion_fails_with_spec_error_code(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exhausted pre-send publish retries end in failed(github_publish_failed) with 0 reviews."""
    _reset(stack, Seed.V4)
    _short_publish_retries(monkeypatch)

    async def always_refuse(request: httpx.Request, _body: dict[str, Any]) -> httpx.Response | None:
        raise httpx.ConnectError("connection refused", request=request)

    async def scenario() -> tuple[tuple[Any, ...], int, int, list[tuple[str, Any, Any]]]:
        engine, factory = _new_engine_and_factory(stack)
        github = _ChaosGitHub(_github(PLAIN_RULES), on_post_review=always_refuse)
        try:
            async with amqp_channels(stack.rabbitmq_url, SHORT_DELAYS) as channels:
                run_id = await _enqueue_via_signed_webhook(
                    stack, github, channels, engine=engine, factory=factory
                )
                worker = asyncio.create_task(
                    run_worker(
                        _worker_settings(stack),
                        delays=SHORT_DELAYS,
                        github_transport=httpx.MockTransport(github.handle),
                        llm_transport=httpx.MockTransport(_make_async_llm(FakeLlm())),
                    )
                )
                try:
                    settled = await _settled(factory, run_id, worker, timeout=30)
                    await _completed_check_run(github.base)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
            return (
                settled,
                github.post_review_count,
                len(github.reviews),
                await tools(factory, run_id),
            )
        finally:
            await engine.dispose()

    try:
        settled, post_count, review_count, actions = asyncio.run(scenario())
    finally:
        asyncio.run(_reset_topology(stack.rabbitmq_url))

    assert settled[0] == "failed"
    assert settled[2] == "github_publish_failed"
    assert post_count == 4
    assert review_count == 0
    assert sum(1 for tool, _, _ in actions if tool == "github.publish_review") == 4


@pytest.mark.xfail(
    strict=True,
    reason="#732: publication_outcome_unknown is not implemented yet (PIPELINE_SPEC §5.2, §6)",
)
def test_chaos_publish_ambiguous_timeout_exhaustion_reports_publication_outcome_unknown(
    stack: Stack, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ambiguous post-send timeout exhaustion must end with publication_outcome_unknown."""
    _reset(stack, Seed.V4)
    _short_publish_retries(monkeypatch)
    accepted_once = False

    async def scenario() -> tuple[tuple[Any, ...], int]:
        nonlocal accepted_once
        engine, factory = _new_engine_and_factory(stack)

        async def accept_then_timeout(
            request: httpx.Request, body: dict[str, Any]
        ) -> httpx.Response | None:
            nonlocal accepted_once
            if not accepted_once:
                accepted_once = True
                github.accept_review(body)
            raise httpx.ReadTimeout("timeout after POST", request=request)

        async def get_reviews_timeout(request: httpx.Request) -> httpx.Response | None:
            if accepted_once:
                raise httpx.ReadTimeout("timeout reading reviews", request=request)
            return None

        github = _ChaosGitHub(
            _github(PLAIN_RULES),
            on_post_review=accept_then_timeout,
            on_get_reviews=get_reviews_timeout,
        )
        try:
            async with amqp_channels(stack.rabbitmq_url, SHORT_DELAYS) as channels:
                run_id = await _enqueue_via_signed_webhook(
                    stack, github, channels, engine=engine, factory=factory
                )
                worker = asyncio.create_task(
                    run_worker(
                        _worker_settings(stack),
                        delays=SHORT_DELAYS,
                        github_transport=httpx.MockTransport(github.handle),
                        llm_transport=httpx.MockTransport(_make_async_llm(FakeLlm())),
                    )
                )
                try:
                    settled = await _settled(factory, run_id, worker, timeout=30)
                    await _completed_check_run(github.base)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
            return settled, github.post_review_count
        finally:
            await engine.dispose()

    try:
        settled, post_count = asyncio.run(scenario())
    finally:
        asyncio.run(_reset_topology(stack.rabbitmq_url))

    assert post_count == 1
    assert settled[0] == "failed"
    assert settled[2] == "publication_outcome_unknown"


# ---------------------------------------------------------------------------
# AC 6: Stale-head or foreign review with same marker must not block new POST
# ---------------------------------------------------------------------------


@pytest.mark.xfail(
    strict=True,
    reason="#731: _find matches only marker without checking commit_id or bot author",
)
@pytest.mark.parametrize("kind", ["previous_head", "foreign_author"])
def test_chaos_publish_ignores_stale_head_or_foreign_review_with_same_marker(
    stack: Stack, kind: str
) -> None:
    """New head must get its own POST even if a stale-head or foreign review shares the marker."""
    _reset(stack, Seed.V4)

    async def scenario() -> tuple[tuple[Any, ...], int, list[dict[str, Any]]]:
        engine, factory = _new_engine_and_factory(stack)
        run_id_box: list[UUID] = []

        async def return_conflicting_review(_request: httpx.Request) -> httpx.Response | None:
            async with SqlAlchemyRunLifecycleUnitOfWork(factory) as uow:
                ctx = await uow.runs.publish_context(run_id_box[0])
            assert ctx is not None
            commit_id = _STALE_HEAD if kind == "previous_head" else HEAD
            author = "stranger" if kind == "foreign_author" else "reviewer[bot]"
            conflicting = {
                "id": 999,
                "commit_id": commit_id,
                "user": {"login": author},
                "body": f"Old review\n\n<!-- ai-review findings_hash={ctx.findings_hash} -->",
            }
            return httpx.Response(200, json=[conflicting])

        github = _ChaosGitHub(_github(PLAIN_RULES), on_get_reviews=return_conflicting_review)
        try:
            async with amqp_channels(stack.rabbitmq_url, SHORT_DELAYS) as channels:
                run_id = await _enqueue_via_signed_webhook(
                    stack, github, channels, engine=engine, factory=factory
                )
                run_id_box.append(run_id)
                worker = asyncio.create_task(
                    run_worker(
                        _worker_settings(stack),
                        delays=SHORT_DELAYS,
                        github_transport=httpx.MockTransport(github.handle),
                        llm_transport=httpx.MockTransport(_make_async_llm(FakeLlm())),
                    )
                )
                try:
                    settled = await _settled(factory, run_id, worker, timeout=30)
                    await _completed_check_run(github.base)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)
            return settled, github.post_review_count, github.reviews
        finally:
            await engine.dispose()

    try:
        settled, post_count, reviews = asyncio.run(scenario())
    finally:
        asyncio.run(_reset_topology(stack.rabbitmq_url))

    assert settled[0] == "succeeded"
    assert post_count == 1
    assert reviews[0]["commit_id"] == HEAD


# ---------------------------------------------------------------------------
# AC 7: Duplicate AMQP deliveries for review.run and review.publish
# ---------------------------------------------------------------------------


def test_chaos_duplicate_amqp_run_and_publish_deliveries_do_not_duplicate_run_or_review(
    stack: Stack,
) -> None:
    """Duplicate review.run and review.publish AMQP deliveries yield 1 Run and 1 POST."""
    _reset(stack, Seed.V4)

    async def scenario() -> tuple[tuple[Any, ...], int, int, int]:
        engine, factory = _new_engine_and_factory(stack)
        github = _ChaosGitHub(_github(PLAIN_RULES))
        try:
            async with amqp_channels(stack.rabbitmq_url, SHORT_DELAYS) as channels:
                run_id = await _enqueue_via_signed_webhook(
                    stack, github, channels, engine=engine, factory=factory
                )
                # Publish a second identical review.run/v1 copy before starting the worker.
                async with SqlAlchemyRunLifecycleUnitOfWork(factory) as uow:
                    run_msg = await uow.runs.run_message(run_id)
                assert run_msg is not None
                await channels.publisher.publish_confirmed(run_msg)

                worker = asyncio.create_task(
                    run_worker(
                        _worker_settings(stack),
                        delays=SHORT_DELAYS,
                        github_transport=httpx.MockTransport(github.handle),
                        llm_transport=httpx.MockTransport(_make_async_llm(FakeLlm())),
                    )
                )
                try:
                    settled = await _settled(factory, run_id, worker, timeout=30)
                    await _completed_check_run(github.base)
                    # Publish a duplicate review.publish/v1 delivery for the succeeded Run.
                    async with SqlAlchemyRunLifecycleUnitOfWork(factory) as uow:
                        ctx = await uow.runs.publish_context(run_id)
                    assert ctx is not None
                    await channels.publisher.publish_review(
                        ReviewPublishPointer(
                            run_id=run_id,
                            head_sha=ctx.head_sha,
                            findings_hash=ctx.findings_hash,
                            review_event=ctx.review_event or "COMMENT",
                        )
                    )
                    await asyncio.sleep(0.5)
                finally:
                    worker.cancel()
                    await asyncio.gather(worker, return_exceptions=True)

            return (
                settled,
                await _run_count(factory),
                github.post_review_count,
                len(github.reviews),
            )
        finally:
            await engine.dispose()

    try:
        settled, run_count, post_count, review_count = asyncio.run(scenario())
    finally:
        asyncio.run(_reset_topology(stack.rabbitmq_url))

    assert settled[0] == "succeeded"
    assert run_count == 1
    assert post_count == 1
    assert review_count == 1
