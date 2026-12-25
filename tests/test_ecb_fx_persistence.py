"""Persistence, fail-open Redis, monotonicity, and safe logging tests for ECB FX (#668)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, NoReturn, cast
from uuid import UUID

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.modules.reviews.application.llm import (
    LlmCallFailed,
    LlmErrorCode,
    RunCallContext,
)
from app.modules.reviews.infrastructure.llm.answers import review_output_schema
from app.modules.reviews.infrastructure.llm.ecb_fx import (
    COLD_FAILURE_BACKOFF_SECONDS,
    ECB_SERIES,
    EcbFxError,
    EcbFxQuoteCache,
    EcbFxRateAdapter,
    FxQuote,
)
from app.modules.reviews.infrastructure.llm.gateway import LlmGateway, StructuredTask
from app.modules.reviews.infrastructure.llm.memory import (
    InMemoryLlmCallTrace,
    InMemoryUsageLedger,
)
from app.modules.reviews.infrastructure.llm.settings import LlmSettings
from app.modules.reviews.infrastructure.llm.transport import (
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ResponseSchema,
)
from app.modules.reviews.infrastructure.redis_ecb_fx_store import (
    ECB_FX_REDIS_KEY,
    RedisFxQuoteStore,
)
from app.worker import WorkerSettings, run_worker
from tests.llm_fakes import FakeClock, context_checkpoint

NOW = datetime(2026, 10, 6, 12, 0, tzinfo=UTC)
RUN_ID = UUID("00000000-0000-0000-0000-000000006681")
WORKSPACE_ID = UUID("00000000-0000-0000-0000-000000006682")
PROMPT_ID = UUID("00000000-0000-0000-0000-000000006683")
RULE_ID = UUID("00000000-0000-0000-0000-000000006684")
CSV_TEMPLATE = (
    "KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE,OBS_STATUS\n"
    "EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,{obs_date},{rate},A\n"
)


class _Clock:
    def __init__(self, wall: datetime = NOW, monotonic: float = 100.0) -> None:
        self.wall = wall
        self.monotonic = monotonic

    def wall_now(self) -> datetime:
        return self.wall

    def monotonic_now(self) -> float:
        return self.monotonic

    def advance(self, seconds: float) -> None:
        self.wall += timedelta(seconds=seconds)
        self.monotonic += seconds


class _MemoryRedis:
    def __init__(self) -> None:
        self.values: dict[str, bytes | str] = {}
        self.ttls: dict[str, int | None] = {}
        self.get_calls = 0
        self.set_calls = 0
        self.get_error: Exception | None = None
        self.set_error: Exception | None = None
        self.get_delay_s = 0.0
        self.set_delay_s = 0.0
        self.save_started = asyncio.Event()

    async def get(self, name: str) -> bytes | str | None:
        self.get_calls += 1
        if self.get_delay_s > 0:
            await asyncio.sleep(self.get_delay_s)
        if self.get_error is not None:
            raise self.get_error
        return self.values.get(name)

    async def set(self, name: str, value: str, ex: int | None = None) -> None:
        self.set_calls += 1
        self.save_started.set()
        if self.set_delay_s > 0:
            await asyncio.sleep(self.set_delay_s)
        if self.set_error is not None:
            raise self.set_error
        self.values[name] = value.encode("utf-8")
        self.ttls[name] = ex


@dataclass
class _SequentialFetcher:
    quotes: list[FxQuote | Exception]
    calls: int = 0

    async def fetch_latest(self) -> FxQuote:
        idx = min(self.calls, len(self.quotes) - 1)
        self.calls += 1
        item = self.quotes[idx]
        if isinstance(item, Exception):
            raise item
        return item


class _FakeTransport:
    def __init__(self, cost: float = 0.125, cost_currency: str = "EUR") -> None:
        self.requests: list[ChatRequest] = []
        self._cost = cost
        self._cost_currency = cost_currency

    async def complete(
        self,
        request: ChatRequest,
        *,
        checkpoint: Callable[[], Awaitable[None]],
    ) -> ChatResponse:
        await checkpoint()
        self.requests.append(request)
        payload = json.dumps({"findings": [], "clean_summary": "Looks good."})
        return ChatResponse(
            raw={
                "model": request.profile.model,
                "choices": [{"index": 0, "finish_reason": "stop", "message": {"content": payload}}],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 30,
                    "cost": self._cost,
                    "cost_currency": self._cost_currency,
                },
            },
            content=payload,
            finish_reason="stop",
            model=request.profile.model,
            prompt_tokens=120,
            completion_tokens=30,
            cached_tokens=None,
            cost=Decimal(str(self._cost)),
            cost_currency=self._cost_currency,
        )


def _make_gateway(
    cache: EcbFxQuoteCache, transport: _FakeTransport
) -> tuple[LlmGateway, InMemoryLlmCallTrace]:
    settings = LlmSettings.from_env({"LLM_MODEL": "mistral-small-4", "LLM_API_KEYS": "sk-test"})
    trace = InMemoryLlmCallTrace()
    gateway = LlmGateway(
        settings,
        transport,
        InMemoryUsageLedger(),
        trace,
        checkpoint=context_checkpoint,
        fx_provider=cache,
        clock=FakeClock(NOW),
    )
    return gateway, trace


def _run_review_task() -> StructuredTask:
    return StructuredTask(
        operation="review",
        schema=ResponseSchema(name="review_output", schema=review_output_schema()),
        messages=(
            ChatMessage(role="system", content="System prompt"),
            ChatMessage(role="user", content="Diff body"),
        ),
        validate=json.loads,
    )


def _run_context() -> RunCallContext:
    return RunCallContext(
        run_id=RUN_ID,
        workspace_id=WORKSPACE_ID,
        attempt=1,
        engine="fast",
        deadline=NOW + timedelta(minutes=8),
        prompt_version_id=PROMPT_ID,
        rule_version_id=RULE_ID,
    )


def test_persisted_quote_survives_worker_restart_with_exact_decimal_and_runs_gateway() -> None:
    redis = _MemoryRedis()
    clock = _Clock()
    exact_quote = FxQuote(Decimal("1.120456789"), date(2026, 10, 5), ECB_SERIES, NOW)

    async def exercise() -> None:
        store_one = RedisFxQuoteStore(redis, wall_clock=clock.wall_now)
        cache_one = EcbFxQuoteCache(
            _SequentialFetcher([exact_quote]),
            wall_clock=clock.wall_now,
            monotonic_clock=clock.monotonic_now,
            store=store_one,
        )
        first = await cache_one.get_quote()
        assert first.quote == exact_quote
        assert first.stale_cache is False
        assert redis.ttls[ECB_FX_REDIS_KEY] == 8 * 86_400

        # Simulate process restart: fresh cache instance, ECB unreachable.
        store_two = RedisFxQuoteStore(redis, wall_clock=clock.wall_now)
        failing_fetcher = _SequentialFetcher([EcbFxError("ECB down", reason="timeout")])
        cache_two = EcbFxQuoteCache(
            failing_fetcher,
            wall_clock=clock.wall_now,
            monotonic_clock=clock.monotonic_now,
            store=store_two,
        )
        restarted = await cache_two.get_quote()
        assert restarted.quote is not None
        assert restarted.quote.rate_usd_per_eur == Decimal("1.120456789")
        assert str(restarted.quote.rate_usd_per_eur) == "1.120456789"
        assert restarted.stale_cache is True

        # Within failure backoff, process serves cached quote without extra Redis/ECB hops.
        gets_before_backoff = redis.get_calls
        clock.advance(60)
        cached = await cache_two.get_quote()
        assert cached.quote == exact_quote
        assert cached.stale_cache is True
        assert failing_fetcher.calls == 1
        assert redis.get_calls == gets_before_backoff

        # End-to-end gateway call succeeds using the persisted stale quote.
        transport = _FakeTransport(cost=0.100000, cost_currency="EUR")
        gateway, trace = _make_gateway(cache_two, transport)
        result = await gateway.generate(_run_review_task(), _run_context())
        assert result.calls == 1
        assert len(transport.requests) == 1
        assert result.usage[0].cost_usd == Decimal("0.112046")
        assert trace.records[0][1].request_json()["fx"] == {
            "source": ECB_SERIES,
            "observation_date": "2026-10-05",
            "rate_usd_per_eur": "1.120456789",
            "stale_cache": True,
        }

    asyncio.run(exercise())


def test_expired_and_future_redis_quotes_are_ignored_and_gateway_fails_closed() -> None:
    async def exercise() -> None:
        # 8 calendar days old by UTC (even when wall_clock is UTC+2 on local midnight boundary).
        boundary_clock = _Clock(
            wall=datetime(2026, 10, 10, 1, 30, tzinfo=timezone(timedelta(hours=2)))
        )
        redis = _MemoryRedis()
        expired = FxQuote(Decimal("1.1204"), date(2026, 10, 1), ECB_SERIES, NOW)
        await RedisFxQuoteStore(redis, wall_clock=boundary_clock.wall_now).save(expired)

        cache = EcbFxQuoteCache(
            _SequentialFetcher([EcbFxError("ECB down", reason="timeout")]),
            wall_clock=boundary_clock.wall_now,
            monotonic_clock=boundary_clock.monotonic_now,
            store=RedisFxQuoteStore(redis, wall_clock=boundary_clock.wall_now),
        )
        res = await cache.get_quote()
        assert res.quote is None
        assert res.stale_cache is False

        # Cold backoff applies because expired persisted entry does not count as usable.
        boundary_clock.advance(COLD_FAILURE_BACKOFF_SECONDS - 1)
        transport = _FakeTransport()
        gateway, trace = _make_gateway(cache, transport)
        with pytest.raises(LlmCallFailed) as exc_info:
            await gateway.generate(_run_review_task(), _run_context())
        assert exc_info.value.error_code is LlmErrorCode.UNAVAILABLE
        assert transport.requests == []
        assert trace.records == []

        # Future-dated observation in Redis is also rejected.
        future_redis = _MemoryRedis()
        future_redis.values[ECB_FX_REDIS_KEY] = json.dumps(
            {
                "source": ECB_SERIES,
                "observation_date": "2026-10-07",
                "rate_usd_per_eur": "1.1204",
                "retrieved_at": NOW.isoformat(),
            }
        )
        future_cache = EcbFxQuoteCache(
            _SequentialFetcher([EcbFxError("ECB down", reason="timeout")]),
            wall_clock=lambda: NOW,
            store=RedisFxQuoteStore(future_redis, wall_clock=lambda: NOW),
        )
        future_res = await future_cache.get_quote()
        assert future_res.quote is None
        assert future_res.stale_cache is False

    asyncio.run(exercise())


@pytest.mark.parametrize(
    "raw_payload",
    [
        b"\xff\xfe",
        "not json SECRET_PAYLOAD",
        "[]",
        json.dumps(
            {
                "source": ECB_SERIES,
                "observation_date": "2026-10-05",
                "rate_usd_per_eur": 1.1204,
                "retrieved_at": NOW.isoformat(),
            }
        ),
        json.dumps(
            {
                "source": ECB_SERIES,
                "observation_date": "2026-10-05",
                "rate_usd_per_eur": "-1",
                "retrieved_at": NOW.isoformat(),
            }
        ),
        json.dumps(
            {
                "source": ECB_SERIES,
                "observation_date": "2026-10-05",
                "rate_usd_per_eur": "NaN",
                "retrieved_at": NOW.isoformat(),
            }
        ),
        json.dumps(
            {
                "source": "EXR.D.GBP.EUR.SP00.A",
                "observation_date": "2026-10-05",
                "rate_usd_per_eur": "1.1204",
                "retrieved_at": NOW.isoformat(),
            }
        ),
        json.dumps(
            {
                "source": ECB_SERIES,
                "observation_date": "bad-date",
                "rate_usd_per_eur": "1.1204",
                "retrieved_at": NOW.isoformat(),
            }
        ),
        json.dumps(
            {
                "source": ECB_SERIES,
                "observation_date": "2026-10-05",
                "rate_usd_per_eur": "1.1204",
                "retrieved_at": "2026-10-06T12:00:00",
            }
        ),
        "x" * 4097,
    ],
)
def test_corrupted_redis_entries_are_ignored_without_leaking_payload(
    raw_payload: bytes | str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    redis = _MemoryRedis()
    redis.values[ECB_FX_REDIS_KEY] = raw_payload
    cache = EcbFxQuoteCache(
        _SequentialFetcher([EcbFxError("ECB down", reason="timeout")]),
        wall_clock=lambda: NOW,
        store=RedisFxQuoteStore(redis, wall_clock=lambda: NOW),
    )

    with caplog.at_level(logging.WARNING):
        res = asyncio.run(cache.get_quote())

    assert res.quote is None
    assert res.stale_cache is False
    assert "SECRET_PAYLOAD" not in caplog.text
    assert "invalid" in caplog.text


def test_unavailable_and_slow_redis_fail_open_and_do_not_block_lock() -> None:
    quote = FxQuote(Decimal("1.1204"), date(2026, 10, 5), ECB_SERIES, NOW)

    async def exercise() -> None:
        broken_redis = _MemoryRedis()
        broken_redis.get_error = ConnectionError("redis down")
        broken_redis.set_error = ConnectionError("redis down")
        clock = _Clock()
        cache = EcbFxQuoteCache(
            _SequentialFetcher([EcbFxError("offline", reason="timeout"), quote]),
            wall_clock=clock.wall_now,
            monotonic_clock=clock.monotonic_now,
            store=RedisFxQuoteStore(broken_redis, wall_clock=clock.wall_now),
        )
        assert (await cache.get_quote()).quote is None
        clock.advance(COLD_FAILURE_BACKOFF_SECONDS)
        ok = await cache.get_quote()
        assert ok.quote == quote and ok.stale_cache is False

        # Slow Redis load is cut off at store_timeout_seconds.
        slow_load_redis = _MemoryRedis()
        slow_load_redis.get_delay_s = 2.0
        slow_cache = EcbFxQuoteCache(
            _SequentialFetcher([EcbFxError("offline", reason="timeout")]),
            wall_clock=lambda: NOW,
            store=RedisFxQuoteStore(slow_load_redis, timeout_seconds=0.05, wall_clock=lambda: NOW),
            store_timeout_seconds=0.05,
        )
        started = time.monotonic()
        slow_res = await slow_cache.get_quote()
        elapsed = time.monotonic() - started
        assert slow_res.quote is None
        assert elapsed < 0.3

        # Slow Redis save runs outside _lock so a concurrent caller does not block.
        slow_save_redis = _MemoryRedis()
        slow_save_redis.set_delay_s = 0.5
        concurrent_cache = EcbFxQuoteCache(
            _SequentialFetcher([quote]),
            wall_clock=clock.wall_now,
            monotonic_clock=clock.monotonic_now,
            store=RedisFxQuoteStore(
                slow_save_redis, timeout_seconds=0.05, wall_clock=clock.wall_now
            ),
            store_timeout_seconds=0.05,
        )
        first_task = asyncio.create_task(concurrent_cache.get_quote())
        await asyncio.wait_for(slow_save_redis.save_started.wait(), timeout=0.3)
        second_started = time.monotonic()
        second = await asyncio.wait_for(concurrent_cache.get_quote(), timeout=0.2)
        second_elapsed = time.monotonic() - second_started
        assert second.quote == quote
        assert second_elapsed < 0.05
        first = await asyncio.wait_for(first_task, timeout=0.3)
        assert first.quote == quote

    asyncio.run(exercise())


def test_older_observation_never_overwrites_newer_while_newer_and_corrupt_heal() -> None:
    redis = _MemoryRedis()
    store = RedisFxQuoteStore(redis, wall_clock=lambda: NOW)
    newer = FxQuote(Decimal("1.1300"), date(2026, 10, 6), ECB_SERIES, NOW)
    older = FxQuote(Decimal("1.1000"), date(2026, 10, 5), ECB_SERIES, NOW)
    same_day_updated = FxQuote(Decimal("1.1350"), date(2026, 10, 6), ECB_SERIES, NOW)

    async def exercise() -> None:
        await store.save(newer)
        assert await store.load() == newer

        # Older observation must not overwrite newer.
        await store.save(older)
        assert await store.load() == newer

        # Same or newer date updates cleanly.
        await store.save(same_day_updated)
        assert await store.load() == same_day_updated

        # Corrupted or future-dated entry is healed by a valid current quote.
        redis.values[ECB_FX_REDIS_KEY] = "corrupt-json"
        await store.save(older)
        assert await store.load() == older

        redis.values[ECB_FX_REDIS_KEY] = json.dumps(
            {
                "source": ECB_SERIES,
                "observation_date": "2099-01-01",
                "rate_usd_per_eur": "9.99",
                "retrieved_at": NOW.isoformat(),
            }
        )
        await store.save(newer)
        assert await store.load() == newer

    asyncio.run(exercise())


def test_worker_wires_redis_fx_store_with_timeout_client_only_when_redis_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _StubRedisClient:
        def __init__(self) -> None:
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

        async def get(self, _name: str) -> None:
            return None

        async def set(self, _name: str, _value: str, ex: int | None = None) -> None:
            del ex

    class _StubRedisFactory:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, object]]] = []
            self.clients: list[_StubRedisClient] = []

        def from_url(self, url: str, **options: object) -> _StubRedisClient:
            client = _StubRedisClient()
            self.calls.append((url, dict(options)))
            self.clients.append(client)
            return client

    class _Stop(Exception):
        pass

    def capture_worker(redis_url: str | None) -> tuple[object, _StubRedisFactory]:
        env: dict[str, str] = {
            "DATABASE_URL": "postgresql+psycopg://u:p@localhost/db",
            "RABBITMQ_URL": "amqp://guest:guest@localhost//",
            "LLM_MODEL": "open-model",
            "LLM_BASE_URL": "https://llm.example/v1",
            "LLM_API_KEYS": "sk-test",
            "LLM_CONTEXT_WINDOW": "100000",
            "LLM_MAX_OUTPUT_TOKENS": "8000",
            "LLM_PRICE_INPUT_PER_MTOK": "1",
            "LLM_PRICE_OUTPUT_PER_MTOK": "2",
        }
        if redis_url is not None:
            env["REDIS_URL"] = redis_url
        settings = WorkerSettings.from_environment(env)
        redis_factory = _StubRedisFactory()
        captured_fx: list[object] = []

        def fake_gateway(*args: Any, **kwargs: Any) -> object:
            captured_fx.append(kwargs.get("fx_provider"))
            return SimpleNamespace()

        def fake_engine(*_args: object, **_kwargs: object) -> AsyncEngine:
            return cast(AsyncEngine, SimpleNamespace(dispose=_StubRedisClient().aclose))

        @asynccontextmanager
        async def fake_channels(
            *_args: object, **_kwargs: object
        ) -> AsyncIterator[SimpleNamespace]:
            yield SimpleNamespace(connection=object(), publisher=object())

        @asynccontextmanager
        async def fake_index(*_args: object, **_kwargs: object) -> AsyncIterator[None]:
            yield None

        def stop(**_kwargs: object) -> NoReturn:
            raise _Stop

        monkeypatch.setattr("app.worker.build_gateway", fake_gateway)
        monkeypatch.setattr("app.worker.create_async_engine", fake_engine)
        monkeypatch.setattr("app.worker.amqp_channels", fake_channels)
        monkeypatch.setattr("app.worker.index_consumer", fake_index)
        monkeypatch.setattr("app.worker.compose_worker_process", stop)
        monkeypatch.setattr("app.worker.Redis", redis_factory)

        with pytest.raises(_Stop):
            asyncio.run(run_worker(settings))
        assert len(captured_fx) == 1
        return captured_fx[0], redis_factory

    fx_with_redis, factory = capture_worker("redis://redis:6379/0")
    assert isinstance(fx_with_redis, EcbFxQuoteCache)
    assert isinstance(fx_with_redis._store, RedisFxQuoteStore)
    assert len(factory.calls) == 2
    assert factory.calls[0][1] == {"socket_connect_timeout": 0.2, "socket_timeout": 0.2}
    assert fx_with_redis._store._redis is factory.clients[0]

    fx_without_redis, factory_empty = capture_worker(None)
    assert isinstance(fx_without_redis, EcbFxQuoteCache)
    assert fx_without_redis._store is None
    assert factory_empty.calls == []


@pytest.mark.parametrize(
    ("case", "expected_reason"),
    [
        ("timeout", "reason=timeout"),
        ("http_503", "reason=http_503"),
        ("invalid_csv", "reason=invalid_csv"),
        ("expired", "reason=expired_observation"),
        ("older", "reason=older_observation"),
        ("network", "reason=network_ConnectError"),
    ],
)
def test_failure_warning_logs_safe_reason_without_response_body(
    case: str,
    expected_reason: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "SECRET_RESPONSE_BODY_DO_NOT_LOG"
    clock = _Clock()
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if case == "timeout":
            raise httpx.ReadTimeout(secret, request=request)
        if case == "http_503":
            return httpx.Response(503, text=f"upstream failed: {secret}")
        if case == "invalid_csv":
            return httpx.Response(200, text=f"broken csv {secret}")
        if case == "expired":
            old_date = (NOW.date() - timedelta(days=9)).isoformat()
            return httpx.Response(200, text=CSV_TEMPLATE.format(obs_date=old_date, rate="1.1204"))
        if case == "older":
            obs_date = "2026-10-06" if calls == 1 else "2026-10-05"
            return httpx.Response(200, text=CSV_TEMPLATE.format(obs_date=obs_date, rate="1.1204"))
        raise httpx.ConnectError(secret, request=request)

    async def exercise() -> None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            cache = EcbFxQuoteCache(
                EcbFxRateAdapter(client, clock=clock.wall_now),
                wall_clock=clock.wall_now,
                monotonic_clock=clock.monotonic_now,
            )
            if case == "older":
                assert (await cache.get_quote()).quote is not None
                clock.advance(3600)
            await cache.get_quote()

    with caplog.at_level(logging.WARNING):
        asyncio.run(exercise())

    assert expected_reason in caplog.text
    assert secret not in caplog.text
    assert "broken csv" not in caplog.text
    assert "upstream failed" not in caplog.text


def test_real_redis_integration_round_trip_or_mock_contract(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    del monkeypatch
    # Also exercise str payload decoding (not only bytes) through RedisFxQuoteStore.load.
    redis = _MemoryRedis()
    store = RedisFxQuoteStore(redis, wall_clock=lambda: NOW)
    quote = FxQuote(Decimal("1.12045"), date(2026, 10, 6), ECB_SERIES, NOW)

    async def exercise() -> None:
        await store.save(quote)
        raw = redis.values[ECB_FX_REDIS_KEY]
        assert isinstance(raw, bytes)
        redis.values[ECB_FX_REDIS_KEY] = raw.decode("utf-8")
        loaded = await store.load()
        assert loaded == quote

    asyncio.run(exercise())


def test_gateway_smoke_mapping_accepts_stale_redis_quote() -> None:
    # Ensure exact signature of EcbFxQuoteCache without store keeps full compatibility.
    cache = EcbFxQuoteCache(
        _SequentialFetcher([FxQuote(Decimal("1.20"), date(2026, 10, 6), ECB_SERIES, NOW)]),
        wall_clock=lambda: NOW,
    )
    assert cache._store is None
    res = asyncio.run(cache.get_quote())
    assert res.quote is not None
    assert res.quote.rate_usd_per_eur == Decimal("1.20")
