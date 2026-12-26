"""The review-result cache of the worker process (#315).

The test starts the process gateway and reads which Redis client it holds.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, NoReturn, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.modules.reviews.infrastructure.llm.gateway import LlmGateway
from app.modules.reviews.infrastructure.redis_review_result_cache import RedisReviewResultCache
from app.worker import WorkerSettings, run_worker

_WORKER_REDIS_URL = "redis://cache.example.test:6379/4"
_WORKER_BASE_ENV = {
    "DATABASE_URL": "postgresql+psycopg://unused/unused",
    "RABBITMQ_URL": "amqp://unused/unused",
    "LLM_MODEL": "test-model",
    "LLM_BASE_URL": "https://llm.test/v1",
    "LLM_API_KEYS": "test-key",
    "LLM_CONTEXT_WINDOW": "100000",
    "LLM_MAX_OUTPUT_TOKENS": "8000",
    "LLM_PRICE_INPUT_PER_MTOK": "1",
    "LLM_PRICE_OUTPUT_PER_MTOK": "2",
}
_RESULT_CACHE_SOCKET_OPTIONS = {
    "socket_connect_timeout": 0.2,
    "socket_timeout": 0.2,
}


class _StopWorkerStartup(Exception):
    """End process startup once the composed gateway is visible."""


class _GatewayResultCacheCapture:
    """Record ``LlmGateway``'s public cache and source state reader, then build it."""

    def __init__(self) -> None:
        self.caches: list[object] = []
        self.source_run_states: list[object] = []

    def __call__(self, *args: Any, **kwargs: Any) -> LlmGateway:
        self.caches.append(kwargs.get("result_cache"))
        self.source_run_states.append(kwargs.get("source_run_state"))
        return LlmGateway(*args, **kwargs)


class _WorkerRedisClient:
    def __init__(self) -> None:
        self.closed = False
        self.read_keys: list[str] = []

    async def aclose(self) -> None:
        self.closed = True

    async def get(self, name: str) -> None:
        self.read_keys.append(name)

    async def set(self, name: str, value: str, ex: int | None = None) -> None:
        raise AssertionError((name, value, ex))


class _WorkerRedisDouble:
    """Stand-in for ``Redis.from_url``: one client per call, options recorded."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, object]]] = []
        self.clients: list[_WorkerRedisClient] = []

    def from_url(self, url: str, **options: object) -> _WorkerRedisClient:
        client = _WorkerRedisClient()
        self.calls.append((url, dict(options)))
        self.clients.append(client)
        return client


def _start_worker_gateway(
    monkeypatch: pytest.MonkeyPatch, redis_url: str | None
) -> tuple[object, _WorkerRedisDouble]:
    env = dict(_WORKER_BASE_ENV)
    if redis_url is not None:
        env["REDIS_URL"] = redis_url
    settings = WorkerSettings.from_environment(env)
    redis = _WorkerRedisDouble()
    engine = _WorkerRedisClient()
    constructed = _GatewayResultCacheCapture()
    seen: list[object] = []

    def create_engine(*args: object, **kwargs: object) -> AsyncEngine:
        return cast(AsyncEngine, SimpleNamespace(dispose=engine.aclose))

    @asynccontextmanager
    async def channels(*args: object, **kwargs: object) -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(connection=object(), publisher=object())

    @asynccontextmanager
    async def index(*args: object, **kwargs: object) -> AsyncIterator[None]:
        yield None

    def stop_at_composition(**kwargs: object) -> NoReturn:
        seen.append(kwargs["gateway"])
        raise _StopWorkerStartup

    monkeypatch.setattr("app.bootstrap.llm_gateway.LlmGateway", constructed)
    monkeypatch.setattr("app.worker.create_async_engine", create_engine)
    monkeypatch.setattr("app.worker.amqp_channels", channels)
    monkeypatch.setattr("app.worker.index_consumer", index)
    monkeypatch.setattr("app.worker.compose_worker_process", stop_at_composition)
    monkeypatch.setattr("app.worker.Redis", redis)
    with pytest.raises(_StopWorkerStartup):
        asyncio.run(run_worker(settings))

    assert engine.closed
    assert len(seen) == 1
    assert isinstance(seen[0], LlmGateway)
    # The gateway of runs, then the one of simulations: a run must never be served an answer
    # about pasted code.
    assert len(constructed.caches) == 2
    assert constructed.caches[1] is None
    assert callable(constructed.source_run_states[0])
    return constructed.caches[0], redis


def _clients_for(
    redis: _WorkerRedisDouble, options: Mapping[str, object]
) -> list[_WorkerRedisClient]:
    return [
        client
        for (_, call_options), client in zip(redis.calls, redis.clients, strict=True)
        if call_options == options
    ]


def test_worker_gateway_uses_result_cache_only_when_redis_url_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache, redis = _start_worker_gateway(monkeypatch, _WORKER_REDIS_URL)
    assert isinstance(cache, RedisReviewResultCache)
    cache_clients = _clients_for(redis, _RESULT_CACHE_SOCKET_OPTIONS)
    shared_clients = _clients_for(redis, {})
    assert len(redis.calls) == 2
    assert all(url == _WORKER_REDIS_URL for url, _options in redis.calls)
    assert len(cache_clients) == 1
    assert len(shared_clients) == 1
    assert asyncio.run(cache.get("review-result:probe")) is None
    assert cache_clients[0].read_keys == ["review-result:probe"]
    assert shared_clients[0].read_keys == []
    assert cache_clients[0].closed
    assert shared_clients[0].closed

    for absent in (None, ""):
        idle_cache, idle_redis = _start_worker_gateway(monkeypatch, absent)
        assert idle_redis.calls == []
        assert idle_cache is None
