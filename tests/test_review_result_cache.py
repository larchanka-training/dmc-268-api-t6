"""Review-result cache key, Redis adapter, and gateway hit/miss (#315).

The expected digest is the SHA-256 of a literal canonical JSON string. Message
text reaches the key only through ``rendered_messages_sha256``. The adapter
tests use an in-memory Redis double: a round trip, a fail-closed read, and a
value that is too large to store. The gateway tests drive ``LlmGateway`` with one
in-memory result cache and assert hits, misses, and fail-closed reads through the public
generate result. The worker composition test starts the process gateway and reads which
Redis client it holds.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace
from typing import Any, NoReturn, cast
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from app.common.domain.run_enums import RunStatus
from app.modules.reviews.application.check_runs import RunProviderCheckpoint
from app.modules.reviews.application.conventions import (
    ConventionsRequest,
)
from app.modules.reviews.application.execute_review import (
    ReviewReply,
)
from app.modules.reviews.application.llm import (
    LlmCallRecord,
    LlmUsage,
    ManifestEntry,
    RunCallContext,
)
from app.modules.reviews.application.policy_snapshot import (
    AGENTS_DOCUMENT_PATH,
    POLICY_SNAPSHOT_SCHEMA_VERSION,
    RULES_DOCUMENT_PATH,
    CallManifest,
    PolicySnapshot,
)
from app.modules.reviews.application.prompt_builder import (
    ChangedFile,
    DiffLine,
    PullRequestMeta,
    RepoConventions,
    ReviewContext,
    file_block_id,
)
from app.modules.reviews.application.reflection_pass import (
    CandidateFindingItem,
    VerifierPromptBuilder,
)
from app.modules.reviews.application.review_output import EvidenceRef, ReviewFindingV2
from app.modules.reviews.application.review_result_cache import (
    ReviewResultIdentity,
    ReviewResultModel,
    ReviewResultOperation,
    ReviewResultSourceState,
    review_result_cache_key,
    stored_review_result,
)
from app.modules.reviews.infrastructure.llm.answers import InvalidAnswer, verifier_output_schema
from app.modules.reviews.infrastructure.llm.gateway import (
    GatewayResult,
    LlmGateway,
    StructuredTask,
    rendered_messages_sha256,
)
from app.modules.reviews.infrastructure.llm.memory import InMemoryLlmCallTrace, InMemoryUsageLedger
from app.modules.reviews.infrastructure.llm.models import (
    GatewayConventionsModel,
    GatewayReviewModel,
    GatewayVerifierModel,
)
from app.modules.reviews.infrastructure.llm.settings import (
    GatewayPolicy,
    LlmSettings,
    ModelProfile,
)
from app.modules.reviews.infrastructure.llm.transport import (
    ChatMessage,
    ChatRequest,
    ChatResponse,
    ResponseSchema,
    TransportPaymentRequired,
)
from app.modules.reviews.infrastructure.redis_review_result_cache import (
    REVIEW_RESULT_CACHE_SOCKET_TIMEOUT_SECONDS,
    RedisReviewResultCache,
)
from app.worker import WorkerSettings, run_worker
from tests.llm_fakes import FakeClock, context_checkpoint
from tests.policy_snapshot_fakes import (
    make_complete_execution_profile,
    make_complete_prompt_bindings,
    make_policy_document_missing,
    make_policy_document_present,
)
from tests.review_result_cache_fakes import (
    _BASE_MESSAGES,
    _PROMPT_A,
    _REPO_A,
    _chat,
    _MemoryCache,
    _model,
    _NoMeta,
    _QueueTransport,
    _Spec,
)

_REPO_B = UUID("22222222-2222-2222-2222-222222222222")
_MODEL = ReviewResultModel(provider="openai", model_id="gpt-test")
_RENDERED_LITERAL = "a" * 64
_OPTIONS_LITERAL = "b" * 64

# Hand-written canonical JSON: sorted keys, compact separators, raw UTF-8.
_EXACT_CANONICAL_JSON = (
    '{"model":{"model_id":"gpt-test","provider":"openai"},'
    '"namespace":"review-result-v1","operation":"review",'
    '"output_schema_version":"review-output.schema.v2","profile_version":"profile-v1",'
    '"prompt_version":"ревью-v1",'
    '"rendered_input_digest":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",'
    '"repository_id":"11111111-1111-1111-1111-111111111111",'
    '"request_options_digest":"bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"}'
)


def _rendered(code: str, policy: str, rules: str) -> str:
    messages = (
        ChatMessage(role="system", content=rules),
        ChatMessage(role="user", content=policy),
        ChatMessage(role="user", content=code),
    )
    return rendered_messages_sha256(messages)


def _identity(
    rendered: str,
    *,
    repository_id: UUID = _REPO_A,
    operation: ReviewResultOperation = ReviewResultOperation.REVIEW,
    model: ReviewResultModel = _MODEL,
    prompt_version: str = "prompt-v1",
    output_schema_version: str = "review-output.schema.v2",
    profile_version: str = "profile-v1",
    request_options_digest: str = "c" * 64,
) -> ReviewResultIdentity:
    return ReviewResultIdentity(
        operation=operation,
        repository_id=repository_id,
        model=model,
        prompt_version=prompt_version,
        output_schema_version=output_schema_version,
        profile_version=profile_version,
        rendered_input_digest=rendered,
        request_options_digest=request_options_digest,
    )


def test_key_misses_when_code_policy_or_rules_text_changes() -> None:
    code = "def add(left, right):\n    return left + right\n"
    policy = "Do not allow secrets in the diff."
    rules = "Name functions with verbs."
    rendered = _rendered(code, policy, rules)
    base_key = review_result_cache_key(_identity(rendered))

    assert review_result_cache_key(_identity(rendered)) == base_key

    code_key = review_result_cache_key(_identity(_rendered(code + "\n", policy, rules)))
    policy_key = review_result_cache_key(_identity(_rendered(code, policy + " extra", rules)))
    rules_key = review_result_cache_key(_identity(_rendered(code, policy, rules + " extra")))
    assert code_key != base_key
    assert policy_key != base_key
    assert rules_key != base_key
    assert len({base_key, code_key, policy_key, rules_key}) == 4

    verification_key = review_result_cache_key(
        _identity(rendered, operation=ReviewResultOperation.VERIFICATION)
    )
    assert verification_key != base_key


def test_key_misses_when_model_prompt_schema_or_profile_changes() -> None:
    rendered = _rendered("def add():\n    return 1\n", "policy text", "rule text")
    base_key = review_result_cache_key(_identity(rendered))

    model_key = review_result_cache_key(
        _identity(rendered, model=ReviewResultModel(provider="openai", model_id="gpt-other"))
    )
    provider_key = review_result_cache_key(
        _identity(rendered, model=ReviewResultModel(provider="other", model_id="gpt-test"))
    )
    prompt_key = review_result_cache_key(_identity(rendered, prompt_version="prompt-v2"))
    schema_key = review_result_cache_key(
        _identity(rendered, output_schema_version="verifier-output.schema.v1")
    )
    profile_key = review_result_cache_key(_identity(rendered, profile_version="profile-v2"))
    options_key = review_result_cache_key(_identity(rendered, request_options_digest="d" * 64))

    assert model_key != base_key
    assert provider_key != base_key
    assert prompt_key != base_key
    assert schema_key != base_key
    assert profile_key != base_key
    assert options_key != base_key
    assert (
        len({base_key, model_key, provider_key, prompt_key, schema_key, profile_key, options_key})
        == 7
    )


_SOURCE_RUN = UUID("00000000-0000-4000-8000-000000000401")
_SOURCE_CALL = UUID("00000000-0000-4000-8000-000000000402")
_SOURCE_MANIFEST = UUID("00000000-0000-4000-8000-000000000403")


def test_stored_review_result_reads_a_uuid_source_and_rejects_a_bad_one() -> None:
    answer = {"n": 1}
    unpacked = stored_review_result(
        {
            "answer": answer,
            "source": {
                "run_id": "00000000-0000-4000-8000-000000000401",
                "call_id": "00000000-0000-4000-8000-000000000402",
                "manifest_id": "00000000-0000-4000-8000-000000000403",
            },
        }
    )
    assert unpacked is not None
    parsed, source = unpacked
    assert parsed == {"n": 1}
    assert source.run_id == _SOURCE_RUN
    assert source.call_id == _SOURCE_CALL
    assert source.manifest_id == _SOURCE_MANIFEST

    assert (
        stored_review_result({"answer": answer, "source": {"call_id": None, "manifest_id": None}})
        is None
    )
    assert (
        stored_review_result(
            {"answer": answer, "source": {"run_id": None, "call_id": None, "manifest_id": None}}
        )
        is None
    )
    assert (
        stored_review_result(
            {"answer": answer, "source": {"run_id": 1, "call_id": None, "manifest_id": None}}
        )
        is None
    )
    assert (
        stored_review_result(
            {
                "answer": answer,
                "source": {"run_id": "not-a-uuid", "call_id": None, "manifest_id": None},
            }
        )
        is None
    )
    assert (
        stored_review_result(
            {
                "answer": answer,
                "source": {
                    "run_id": "00000000-0000-4000-8000-000000000401",
                    "call_id": "not-a-uuid",
                    "manifest_id": None,
                },
            }
        )
        is None
    )
    assert (
        stored_review_result(
            {
                "answer": answer,
                "source": {
                    "run_id": "00000000-0000-4000-8000-000000000401",
                    "call_id": 123,
                    "manifest_id": None,
                },
            }
        )
        is None
    )
    assert (
        stored_review_result(
            {
                "answer": answer,
                "source": {
                    "run_id": "00000000-0000-4000-8000-000000000401",
                    "call_id": None,
                    "manifest_id": 123,
                },
            }
        )
        is None
    )


def test_same_input_in_two_repositories_does_not_share_a_key() -> None:
    rendered = _rendered("def add():\n    return 1\n", "policy text", "rule text")
    left = review_result_cache_key(_identity(rendered, repository_id=_REPO_A))
    right = review_result_cache_key(_identity(rendered, repository_id=_REPO_B))

    assert left != right
    assert left.startswith("review-result:")
    assert right.startswith("review-result:")
    assert left.removeprefix("review-result:") != right.removeprefix("review-result:")

    exact = review_result_cache_key(
        _identity(
            _RENDERED_LITERAL,
            prompt_version="ревью-v1",
            request_options_digest=_OPTIONS_LITERAL,
        )
    )
    expected = "review-result:" + sha256(_EXACT_CANONICAL_JSON.encode("utf-8")).hexdigest()
    assert exact == expected


# 256 KiB is the Redis blob ceiling in SYSTEM_DESIGN §10. One KiB is 1024 bytes.
_MAX_STORED_BYTES = 256 * 1024
_CUSTOMER_CODE = "customer-code-should-not-be-logged-315"


@dataclass
class _FakeRedis:
    """In-memory Redis double that records TTL and can fail or stall a command."""

    values: dict[str, bytes] = field(default_factory=dict)
    lifetimes: dict[str, int | None] = field(default_factory=dict)
    broken: bool = False
    hang: bool = False

    async def get(self, name: str) -> bytes | None:
        await self._before_command()
        return self.values.get(name)

    async def set(self, name: str, value: str, ex: int | None = None) -> object:
        await self._before_command()
        self.values[name] = value.encode("utf-8")
        self.lifetimes[name] = ex
        return True

    async def _before_command(self) -> None:
        if self.hang:
            await asyncio.sleep(30)
        if self.broken:
            raise ConnectionError("redis is down")


def test_entry_round_trips_with_blob_cache_ttl() -> None:
    redis = _FakeRedis()
    cache = RedisReviewResultCache(redis)
    key = "review-result:" + "ab" * 32
    stored = {
        "summary": "имя",
        "findings": [{"message": "unclear name", "line": 4, "blocking": True, "note": None}],
        "score": 1.5,
    }

    async def scenario() -> None:
        assert await cache.get(key) is None
        await cache.set(key, stored)
        assert await cache.get(key) == stored

    asyncio.run(scenario())
    assert set(redis.values) == {key}
    recorded = redis.lifetimes[key]
    assert recorded == 604800


def test_miss_unavailable_redis_and_corrupt_entry_return_none(
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert REVIEW_RESULT_CACHE_SOCKET_TIMEOUT_SECONDS == 0.2
    redis = _FakeRedis()
    cache = RedisReviewResultCache(redis)
    key = "review-result:unavailable"
    logger = "app.modules.reviews.infrastructure.redis_review_result_cache"

    async def scenario() -> None:
        assert await cache.get("review-result:missing", run_id=_CACHE_RUN) is None

        redis.broken = True
        await cache.set(key, {"body": _CUSTOMER_CODE}, run_id=_CACHE_RUN)
        assert await cache.get(key, run_id=_CACHE_RUN) is None
        assert key not in redis.values

        redis.broken = False
        redis.hang = True
        assert (
            await asyncio.wait_for(
                cache.get(key, run_id=_CACHE_RUN),
                timeout=REVIEW_RESULT_CACHE_SOCKET_TIMEOUT_SECONDS * 2 + 0.05,
            )
            is None
        )
        await asyncio.wait_for(
            cache.set(key, {"body": _CUSTOMER_CODE}, run_id=_CACHE_RUN),
            timeout=REVIEW_RESULT_CACHE_SOCKET_TIMEOUT_SECONDS * 2 + 0.05,
        )
        assert key not in redis.values

        redis.hang = False
        redis.values[key] = f"{{{_CUSTOMER_CODE}".encode()
        assert await cache.get(key, run_id=_CACHE_RUN) is None
        redis.values[key] = json.dumps([_CUSTOMER_CODE]).encode()
        assert await cache.get(key, run_id=_CACHE_RUN) is None
        redis.values[key] = json.dumps(_CUSTOMER_CODE).encode()
        assert await cache.get(key, run_id=_CACHE_RUN) is None
        redis.values[key] = b"null"
        assert await cache.get(key, run_id=_CACHE_RUN) is None
        oversize_valid_json = json.dumps({"body": "a" * (_MAX_STORED_BYTES + 1)}).encode("utf-8")
        assert len(oversize_valid_json) > _MAX_STORED_BYTES
        redis.values[key] = oversize_valid_json
        assert await cache.get(key, run_id=_CACHE_RUN) is None

    with caplog.at_level(logging.WARNING, logger=logger):
        asyncio.run(scenario())

    messages = [record.getMessage() for record in caplog.records if record.name == logger]
    assert any("get" in message and "ConnectionError" in message for message in messages)
    assert any("set" in message and "ConnectionError" in message for message in messages)
    assert any("get" in message and "TimeoutError" in message for message in messages)
    assert any("set" in message and "TimeoutError" in message for message in messages)
    assert any("get" in message and "JSONDecodeError" in message for message in messages)
    assert any("get" in message and "ValueError" in message for message in messages)
    assert all(str(_CACHE_RUN) in message for message in messages)
    assert all(
        getattr(record, "run_id", None) == str(_CACHE_RUN)
        for record in caplog.records
        if record.name == logger
    )
    assert _CUSTOMER_CODE not in caplog.text


def test_oversize_value_is_not_stored(caplog: pytest.LogCaptureFixture) -> None:
    redis = _FakeRedis()
    cache = RedisReviewResultCache(redis)
    key = "review-result:oversize"
    body = "я" * _MAX_STORED_BYTES
    value = {"body": body}
    smallest_utf8 = json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    assert len(body.encode("utf-8")) > _MAX_STORED_BYTES
    assert len(smallest_utf8) > _MAX_STORED_BYTES
    logger = "app.modules.reviews.infrastructure.redis_review_result_cache"

    async def scenario() -> None:
        await cache.set(key, value, run_id=_CACHE_RUN)
        assert await cache.get(key, run_id=_CACHE_RUN) is None

    with caplog.at_level(logging.WARNING, logger=logger):
        asyncio.run(scenario())
    assert redis.values == {}
    assert redis.lifetimes == {}
    messages = [r.getMessage() for r in caplog.records if r.name == logger]
    assert any("skipped" in m and str(_CACHE_RUN) in m for m in messages)


# ---------- gateway hit and miss ----------

_CACHE_NOW = datetime(2026, 10, 28, 12, 0, tzinfo=UTC)
_CACHE_RUN = UUID("00000000-0000-4000-8000-000000000315")
_CACHE_WORKSPACE = UUID("00000000-0000-4000-8000-000000000316")
_PROMPT_B = UUID("00000000-0000-4000-8000-000000000318")
_REPO_C = UUID("33333333-3333-4333-8333-333333333333")
_MAIN = "app/main.py"


def _only_numbered(content: str) -> dict[str, object]:
    """Accept ``{"n": <int>}`` and reject everything else as an invalid answer."""
    try:
        loaded = json.loads(content)
    except json.JSONDecodeError as error:
        raise InvalidAnswer([f"not valid JSON: {error.msg}"]) from None
    if not isinstance(loaded, dict) or isinstance(loaded.get("n"), bool):
        raise InvalidAnswer(["n must be an int"])
    if not isinstance(loaded.get("n"), int):
        raise InvalidAnswer(["n must be an int"])
    return cast(dict[str, object], loaded)


class _StickyTransport:
    """Every call returns the answer last assigned by the test."""

    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.requests: list[ChatRequest] = []
        self.answer = "{}"

    async def complete(
        self, request: ChatRequest, *, checkpoint: RunProviderCheckpoint
    ) -> ChatResponse:
        await checkpoint()
        self.events.append("http")
        self.requests.append(request)
        return _chat(request, self.answer)


class _RaisingCache(_MemoryCache):
    async def get(self, key: str, *, run_id: UUID | None = None) -> dict[str, Any] | None:
        self.gets.append(key)
        self.get_run_ids.append(run_id)
        raise RuntimeError("redis down")

    async def set(self, key: str, value: dict[str, Any], *, run_id: UUID | None = None) -> None:
        self.sets.append(key)
        self.set_run_ids.append(run_id)
        raise RuntimeError("redis down")


class _Ledger(InMemoryUsageLedger):
    def __init__(self, events: list[str] | None = None) -> None:
        super().__init__()
        self.log = events
        self.blocked = False

    async def run_cost_usd(self, run_id: UUID) -> Decimal:
        if self.blocked:
            return Decimal("1000")
        return await super().run_cost_usd(run_id)

    async def record(self, context: RunCallContext, usage: LlmUsage) -> None:
        if self.log is not None:
            self.log.append("ledger")
        await super().record(context, usage)


class _Trace(InMemoryLlmCallTrace):
    def __init__(self, events: list[str] | None = None) -> None:
        super().__init__()
        self.log = events

    async def record_call(self, run_id: UUID, record: LlmCallRecord) -> None:
        if self.log is not None:
            self.log.append("llm.call")
        await super().record_call(run_id, record)

    async def record_result_cache_hit(
        self,
        run_id: UUID,
        operation: str,
        *,
        started_at: datetime,
        source_run_id: UUID,
        source_call_id: UUID | None,
        source_manifest_id: UUID | None,
    ) -> None:
        if self.log is not None:
            self.log.append("llm.result_cache")
        await super().record_result_cache_hit(
            run_id,
            operation,
            started_at=started_at,
            source_run_id=source_run_id,
            source_call_id=source_call_id,
            source_manifest_id=source_manifest_id,
        )


class _FailingHitTrace(InMemoryLlmCallTrace):
    async def record_result_cache_hit(
        self,
        run_id: UUID,
        operation: str,
        *,
        started_at: datetime,
        source_run_id: UUID,
        source_call_id: UUID | None,
        source_manifest_id: UUID | None,
    ) -> None:
        raise RuntimeError("trace down")


class _ManifestLog:
    def __init__(self, events: list[str]) -> None:
        self.events = events
        self.writes = 0
        self.manifest_ids: list[UUID] = []

    async def record_manifest(self, run_id: UUID, entry: ManifestEntry) -> None:
        self.writes += 1
        self.manifest_ids.append(entry.manifest_id)
        self.events.append("manifest")


@dataclass
class _Rig:
    cache: _MemoryCache = field(default_factory=_MemoryCache)
    transport: _QueueTransport = field(default_factory=_QueueTransport)
    ledger: _Ledger = field(default_factory=_Ledger)
    trace: _Trace = field(default_factory=_Trace)
    clock: FakeClock = field(default_factory=lambda: FakeClock(_CACHE_NOW))

    def gateway(
        self,
        spec: _Spec,
        *,
        policy: GatewayPolicy | None = None,
        fallback: ModelProfile | None = None,
        trace: InMemoryLlmCallTrace | None = None,
        source_run_state: ReviewResultSourceState | None = None,
    ) -> LlmGateway:
        verifier = None if spec.verifier_model is None else _model(spec.verifier_model, spec)
        return LlmGateway(
            LlmSettings(
                primary=_model(spec.model, spec),
                fallback=fallback,
                verifier=verifier,
                policy=policy or GatewayPolicy(),
            ),
            self.transport,
            self.ledger,
            trace if trace is not None else self.trace,
            checkpoint=context_checkpoint,
            clock=self.clock,
            result_cache=self.cache,
            source_run_state=source_run_state,
        )


def _context(spec: _Spec, *, run_id: UUID = _CACHE_RUN) -> RunCallContext:
    return RunCallContext(
        run_id=run_id,
        workspace_id=_CACHE_WORKSPACE,
        attempt=1,
        engine="fast",
        deadline=_CACHE_NOW + timedelta(hours=1),
        prompt_version_id=spec.prompt_version_id,
        repository_id=spec.repository_id,
    )


def _task(spec: _Spec) -> StructuredTask:
    return StructuredTask(
        operation=spec.operation,
        messages=spec.messages,
        schema=ResponseSchema(spec.schema_name, {"type": "object"}),
        validate=_only_numbered,
        policy_snapshot=spec.snapshot,
        route=spec.route,
    )


def _cache_snapshot(
    repository_id: UUID,
    *,
    review_checksum: str = "review-checksum-v1",
    verifier_checksum: str = "verifier-checksum-v1",
    schema_version: str = "review-output/v2",
    temperature: str = "0.0",
) -> PolicySnapshot:
    """A snapshot whose key fields are literals. ``generate`` does not load prompt files."""
    return PolicySnapshot(
        schema_version=POLICY_SNAPSHOT_SCHEMA_VERSION,
        snapshot_id=uuid4(),
        run_id=_CACHE_RUN,
        repository_id=repository_id,
        policy_base_sha="b" * 40,
        rules=make_policy_document_present(RULES_DOCUMENT_PATH, "# Rules\nBe careful.\n"),
        agents=make_policy_document_missing(AGENTS_DOCUMENT_PATH),
        ignore_patterns=(),
        ignore_digest="0" * 64,
        parser_profile="rules-markdown/v1",
        parser_version="4.0.0",
        matcher_version="review-ignore/v1",
        limits_version="limits/v1",
        builtin_exclusions_version="builtin-exclusions/v1",
        priority_matcher_version="priority/v1",
        service_defaults_rule_version_id=UUID("00000000-0000-4000-8000-000000000505"),
        defaults_checksum="default-backend.v1",
        prompt_bindings=replace(
            make_complete_prompt_bindings(),
            review_system_checksum=review_checksum,
            verifier_checksum=verifier_checksum,
        ),
        execution_profile=replace(
            make_complete_execution_profile(),
            response_schema_version=schema_version,
            temperature=temperature,
        ),
        policy_digest="d" * 64,
    )


def _with_message(index: int, content: str) -> tuple[ChatMessage, ...]:
    messages = list(_BASE_MESSAGES)
    messages[index] = ChatMessage(messages[index].role, content)
    return tuple(messages)


async def _pair(left: _Spec, right: _Spec) -> tuple[GatewayResult, GatewayResult, _Rig]:
    rig = _Rig()
    rig.transport.answers.extend(['{"n": 1}', '{"n": 2}'])
    first = await rig.gateway(left).generate(_task(left), _context(left))
    second = await rig.gateway(right).generate(_task(right), _context(right))
    return first, second, rig


def _assert_hit(left: _Spec, right: _Spec) -> None:
    first, second, rig = asyncio.run(_pair(left, right))
    assert first.output == {"n": 1}
    assert second.output == {"n": 1}
    assert second.calls == 0
    assert second.usage == ()
    assert len(rig.transport.requests) == 1
    assert len(rig.ledger.events) == 1


def _assert_miss(left: _Spec, right: _Spec) -> None:
    first, second, rig = asyncio.run(_pair(left, right))
    assert first.output == {"n": 1}
    assert second.output == {"n": 2}
    assert len(rig.transport.requests) == 2
    assert len(rig.ledger.events) == 2
    assert [record.kind.value for _, record in rig.trace.records] == ["primary", "primary"]


def test_each_key_part_is_a_miss_and_a_normal_call() -> None:
    legacy = _Spec(repository_id=_REPO_A)
    _assert_hit(legacy, legacy)
    _assert_miss(legacy, replace(legacy, messages=_with_message(2, "other code")))
    _assert_miss(legacy, replace(legacy, messages=_with_message(1, "other policy")))
    _assert_miss(legacy, replace(legacy, messages=_with_message(0, "other rules")))
    _assert_miss(legacy, replace(legacy, model="other-model"))
    _assert_miss(legacy, replace(legacy, prompt_version_id=_PROMPT_B))
    _assert_miss(legacy, replace(legacy, schema_name="ReviewOutputV2"))
    _assert_miss(legacy, replace(legacy, chars_per_token=4.0))
    _assert_miss(legacy, replace(legacy, context_window=50_000))
    _assert_miss(legacy, replace(legacy, max_output_tokens=2_000))
    _assert_miss(legacy, replace(legacy, provider="other-provider"))
    _assert_miss(legacy, replace(legacy, extra_body={"reasoning": {"effort": "low"}}))
    _assert_miss(legacy, replace(legacy, extra_body={"temperature": 0.2}))
    _assert_miss(
        replace(legacy, extra_body={"temperature": 0.2}),
        replace(legacy, extra_body={"temperature": 0.7}),
    )
    _assert_miss(legacy, replace(legacy, repository_id=_REPO_B))
    # Price is not one of the profile fields that change the call.
    _assert_hit(legacy, replace(legacy, expensive=True))

    pinned = _Spec(repository_id=_REPO_C, snapshot=_cache_snapshot(_REPO_A))
    _assert_hit(pinned, replace(pinned, snapshot=_cache_snapshot(_REPO_A)))
    # A snapshot pins the stage checksum, not the run's prompt version id.
    _assert_hit(
        pinned, replace(pinned, prompt_version_id=_PROMPT_B, snapshot=_cache_snapshot(_REPO_A))
    )
    # The name sent in response_format is part of the request body, not the pinned label.
    _assert_miss(
        pinned, replace(pinned, schema_name="IgnoredName", snapshot=_cache_snapshot(_REPO_A))
    )
    _assert_miss(
        pinned, replace(pinned, max_output_tokens=2_000, snapshot=_cache_snapshot(_REPO_A))
    )
    _assert_miss(pinned, replace(pinned, messages=_with_message(2, "other code")))
    _assert_miss(pinned, replace(pinned, model="other-model"))
    _assert_miss(
        pinned, replace(pinned, snapshot=_cache_snapshot(_REPO_A, review_checksum="other-review"))
    )
    _assert_miss(
        pinned,
        replace(pinned, snapshot=_cache_snapshot(_REPO_A, schema_version="review-output/v9")),
    )
    _assert_miss(pinned, replace(pinned, snapshot=_cache_snapshot(_REPO_A, temperature="0.2")))
    _assert_miss(pinned, replace(pinned, snapshot=_cache_snapshot(_REPO_B)))

    verifier = _Spec(
        repository_id=_REPO_A,
        snapshot=_cache_snapshot(_REPO_A),
        operation="verification",
        route="verifier",
        verifier_model="verifier-model",
    )
    _assert_hit(verifier, replace(verifier, snapshot=_cache_snapshot(_REPO_A)))
    _assert_miss(
        verifier, replace(verifier, schema_name="OtherSchema", snapshot=_cache_snapshot(_REPO_A))
    )
    # response_schema_version is inside the pinned profile digest, so the verifier misses
    # even though its output schema id stays the verifier document.
    _assert_miss(
        verifier,
        replace(verifier, snapshot=_cache_snapshot(_REPO_A, schema_version="review-output/v9")),
    )
    _assert_hit(verifier, replace(verifier, model="review-model-changed"))
    _assert_miss(verifier, replace(verifier, verifier_model="verifier-other"))
    _assert_miss(
        verifier,
        replace(verifier, snapshot=_cache_snapshot(_REPO_A, verifier_checksum="other-verifier")),
    )
    _assert_miss(verifier, replace(verifier, messages=_with_message(1, "other policy")))


def test_verifier_schema_id_is_its_own_key_part(monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_verifier_schema_id_miss(monkeypatch))


async def _verifier_schema_id_miss(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the verifier document ``$id`` changes. The provider schema name does not."""
    spec = _Spec(
        repository_id=_REPO_A,
        snapshot=_cache_snapshot(_REPO_A),
        operation="verification",
        route="verifier",
        verifier_model="verifier-model",
    )
    rig = _Rig()
    rig.transport.answers.extend(['{"n": 1}', '{"n": 2}'])
    document = verifier_output_schema()
    first = await rig.gateway(spec).generate(_task(spec), _context(spec))

    def shifted() -> dict[str, Any]:
        copied = dict(document)
        copied["$id"] = "https://example.test/verifier-output/v9"
        return copied

    monkeypatch.setattr(
        "app.modules.reviews.infrastructure.llm.gateway.verifier_output_schema",
        shifted,
    )
    second = await rig.gateway(spec).generate(_task(spec), _context(spec))
    assert first.output == {"n": 1}
    assert second.output == {"n": 2}
    assert len(rig.transport.requests) == 2

    # Same $id/name, edited ResponseSchema body also changes the key digest.
    body_rig = _Rig()
    body_rig.transport.answers.extend(['{"n": 10}', '{"n": 20}'])
    legacy = _Spec(repository_id=_REPO_A)
    schema_v1 = ResponseSchema(
        legacy.schema_name,
        {"type": "object", "properties": {"n": {"type": "integer", "description": "v1"}}},
    )
    schema_v2 = ResponseSchema(
        legacy.schema_name,
        {"type": "object", "properties": {"n": {"type": "integer", "description": "v2"}}},
    )
    before_body = await body_rig.gateway(legacy).generate(
        replace(_task(legacy), schema=schema_v1),
        _context(legacy),
    )
    after_body = await body_rig.gateway(legacy).generate(
        replace(_task(legacy), schema=schema_v2),
        _context(legacy),
    )
    assert before_body.output == {"n": 10}
    assert after_body.output == {"n": 20}
    assert len(body_rig.transport.requests) == 2


def test_cached_verifier_answer_that_fails_the_manifest_check_calls_the_model(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    asyncio.run(_manifest_check_is_a_miss())
    assert "review result cache entry rejected error_type=manifest_check" in caplog.text


async def _manifest_check_is_a_miss() -> None:
    spec = _Spec(
        repository_id=_REPO_A,
        operation="verification",
        route="verifier",
        verifier_model="verifier-model",
    )
    rig = _Rig()
    rig.transport.answers.extend(['{"n": 1}', '{"n": 2}'])
    base = CallManifest(call_id=uuid4(), stage="verification", blocks=())

    def accept(_output: dict[str, object], _manifest: CallManifest) -> list[str]:
        return []

    def reject_one(output: dict[str, object], _manifest: CallManifest) -> list[str]:
        if output.get("n") == 1:
            return ["n must not be 1"]
        return []

    await rig.gateway(spec).generate(
        replace(_task(spec), base_manifest=base, check_answer=accept),
        _context(spec),
    )
    second = await rig.gateway(spec).generate(
        replace(
            _task(spec),
            base_manifest=replace(base, call_id=uuid4()),
            check_answer=reject_one,
        ),
        _context(spec),
    )
    assert second.output == {"n": 2}
    assert second.calls == 1
    assert len(rig.transport.requests) == 2
    assert len(rig.ledger.events) == 2


def test_cached_answer_whose_check_answer_raises_falls_back_to_model(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    spec = _Spec(
        repository_id=_REPO_A,
        operation="verification",
        route="verifier",
        verifier_model="verifier-model",
    )
    rig = _Rig()
    rig.transport.answers.extend(['{"n": 1}', '{"n": 2}'])
    base = CallManifest(call_id=uuid4(), stage="verification", blocks=())

    def exploding_check(output: dict[str, object], _manifest: CallManifest) -> list[str]:
        if output.get("n") == 1:
            raise RuntimeError("manifest validator crashed")
        return []

    first = asyncio.run(
        rig.gateway(spec).generate(
            replace(_task(spec), base_manifest=base, check_answer=lambda _o, _m: []),
            _context(spec),
        )
    )
    second = asyncio.run(
        rig.gateway(spec).generate(
            replace(
                _task(spec),
                base_manifest=replace(base, call_id=uuid4()),
                check_answer=exploding_check,
            ),
            _context(spec),
        )
    )
    assert first.output == {"n": 1}
    assert second.output == {"n": 2}
    assert second.calls == 1
    assert len(rig.transport.requests) == 2
    assert "review result cache entry rejected error_type=RuntimeError" in caplog.text


def test_two_repositories_do_not_share_a_cached_answer() -> None:
    asyncio.run(_two_repositories())


async def _two_repositories() -> None:
    legacy = _Rig()
    legacy.transport.answers.extend(['{"n": 1}', '{"n": 2}', '{"n": 3}'])
    repo_a = _Spec(repository_id=_REPO_A)
    repo_b = _Spec(repository_id=_REPO_B)
    first = await legacy.gateway(repo_a).generate(_task(repo_a), _context(repo_a))
    second = await legacy.gateway(repo_b).generate(_task(repo_b), _context(repo_b))
    again = await legacy.gateway(repo_a).generate(_task(repo_a), _context(repo_a))
    assert first.output == {"n": 1}
    assert second.output == {"n": 2}
    assert again.output == {"n": 1}
    assert again.calls == 0
    assert len(legacy.transport.requests) == 2
    assert len(legacy.ledger.events) == 2

    # The snapshot repository id wins over the call context. A later legacy call
    # with only the context id must not read the snapshot entry.
    pinned = _Rig()
    pinned.transport.answers.extend(['{"n": 1}', '{"n": 2}'])
    stored = _Spec(repository_id=_REPO_C, snapshot=_cache_snapshot(_REPO_A))
    same_snapshot = _Spec(repository_id=_REPO_B, snapshot=_cache_snapshot(_REPO_A))
    context_only = _Spec(repository_id=_REPO_C)
    await pinned.gateway(stored).generate(_task(stored), _context(stored))
    hit = await pinned.gateway(same_snapshot).generate(
        _task(same_snapshot), _context(same_snapshot)
    )
    missed = await pinned.gateway(context_only).generate(
        _task(context_only), _context(context_only)
    )
    assert hit.output == {"n": 1}
    assert hit.calls == 0
    assert missed.output == {"n": 2}
    assert len(pinned.transport.requests) == 2
    assert len(pinned.ledger.events) == 2


def test_corrupt_entry_and_unavailable_cache_call_the_model(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    asyncio.run(_corrupt_and_unavailable())
    assert "llm.result_cache trace write failed" in caplog.text
    assert "redis down" not in caplog.text
    assert (
        f"review result cache set failed run_id={_CACHE_RUN} error_type=RuntimeError" in caplog.text
    )
    assert any(
        record.message.startswith("review result cache get failed")
        and getattr(record, "run_id", None) == str(_CACHE_RUN)
        for record in caplog.records
    )


async def _corrupt_and_unavailable() -> None:
    spec = _Spec(repository_id=_REPO_A)
    planted = _Rig()
    planted.transport.answers.extend(['{"n": 1}', '{"n": 2}', '{"n": 3}'])
    await planted.gateway(spec).generate(_task(spec), _context(spec))
    # A well-formed envelope whose answer fails the current schema is a miss.
    # A bare object is a different miss: it never reaches task.validate.
    if planted.cache.values:
        planted.cache.values[next(iter(planted.cache.values))] = {
            "answer": {"n": "corrupt"},
            "source": {
                "run_id": "00000000-0000-4000-8000-000000000315",
                "call_id": None,
                "manifest_id": None,
            },
        }
    rejected = await planted.gateway(spec).generate(_task(spec), _context(spec))
    assert rejected.output == {"n": 2}
    assert rejected.calls == 1
    replaced = await planted.gateway(spec).generate(_task(spec), _context(spec))
    assert replaced.output == {"n": 2}
    assert replaced.calls == 0
    if planted.cache.values:
        planted.cache.values[next(iter(planted.cache.values))] = {"n": "corrupt"}
    not_envelope = await planted.gateway(spec).generate(_task(spec), _context(spec))
    assert not_envelope.output == {"n": 3}
    assert not_envelope.calls == 1
    assert len(planted.transport.requests) == 3
    assert len(planted.ledger.events) == 3

    down = _Rig(cache=_RaisingCache())
    down.transport.answers.append('{"n": 1}')
    answered = await down.gateway(spec).generate(_task(spec), _context(spec))
    assert answered.output == {"n": 1}
    assert len(down.cache.gets) == 1
    assert len(down.cache.sets) == 1
    assert len(down.transport.requests) == 1
    assert len(down.ledger.events) == 1

    bare = _Spec(repository_id=None)
    skipped = _Rig()
    skipped.transport.answers.extend(['{"n": 1}', '{"n": 2}'])
    await skipped.gateway(bare).generate(_task(bare), _context(bare))
    await skipped.gateway(bare).generate(_task(bare), _context(bare))
    assert skipped.cache.gets == []
    assert skipped.cache.sets == []
    assert len(skipped.transport.requests) == 2

    traced = _Rig()
    traced.transport.answers.extend(['{"n": 1}', '{"n": 1}'])
    await traced.gateway(spec).generate(_task(spec), _context(spec))
    failing = _FailingHitTrace()
    hit = await traced.gateway(spec, trace=failing).generate(_task(spec), _context(spec))
    assert hit.output == {"n": 1}
    assert hit.calls == 0
    assert len(traced.transport.requests) == 1
    assert len(traced.ledger.events) == 1


def test_repair_is_stored_for_the_original_messages_and_fallback_is_not() -> None:
    asyncio.run(_repair_and_fallback())


async def _repair_and_fallback() -> None:
    spec = _Spec(repository_id=_REPO_A)
    repaired = _Rig()
    repaired.transport.answers.extend(["not-json", '{"n": 1}', '{"n": 2}'])
    gateway = repaired.gateway(spec)
    first = await gateway.generate(_task(spec), _context(spec))
    second = await gateway.generate(_task(spec), _context(spec))
    assert first.output == {"n": 1}
    assert second.output == {"n": 1}
    assert second.calls == 0
    assert len(repaired.transport.requests) == 2
    assert len(repaired.ledger.events) == 2
    assert [record.kind.value for _, record in repaired.trace.records] == ["primary", "repair"]

    fallback_model = _model("fallback-model", spec)

    class _Split(_QueueTransport):
        async def complete(
            self, request: ChatRequest, *, checkpoint: RunProviderCheckpoint
        ) -> ChatResponse:
            await checkpoint()
            self.requests.append(request)
            if request.profile.model == "review-model":
                raise TransportPaymentRequired("no credit")
            return _chat(request, '{"n": 1}')

    split = _Split()
    rig = _Rig(transport=split)
    primary = rig.gateway(spec, fallback=fallback_model)
    await primary.generate(_task(spec), _context(spec))
    await primary.generate(_task(spec), _context(spec))
    assert len(split.requests) == 4
    assert [request.profile.model for request in split.requests] == [
        "review-model",
        "fallback-model",
        "review-model",
        "fallback-model",
    ]
    assert len(rig.cache.values) == 0


def _ready_snapshot(repository_id: UUID) -> PolicySnapshot:
    """A snapshot the review and verifier adapters accept, including the pinned verifier."""
    return PolicySnapshot(
        schema_version=POLICY_SNAPSHOT_SCHEMA_VERSION,
        snapshot_id=UUID("00000000-0000-4000-8000-000000000503"),
        run_id=_CACHE_RUN,
        repository_id=repository_id,
        policy_base_sha="b" * 40,
        rules=make_policy_document_present(
            RULES_DOCUMENT_PATH, "# Rules\nAlways sanitize input.\n"
        ),
        agents=make_policy_document_missing(AGENTS_DOCUMENT_PATH),
        ignore_patterns=(),
        ignore_digest="0" * 64,
        parser_profile="rules-markdown/v1",
        parser_version="4.0.0",
        matcher_version="review-ignore/v1",
        limits_version="limits/v1",
        builtin_exclusions_version="builtin-exclusions/v1",
        priority_matcher_version="priority/v1",
        service_defaults_rule_version_id=UUID("00000000-0000-4000-8000-000000000505"),
        defaults_checksum="default-backend.v1",
        prompt_bindings=replace(make_complete_prompt_bindings(), review_system_version="v4"),
        execution_profile=make_complete_execution_profile(),
        policy_digest="d" * 64,
    )


def _review_context(snapshot: PolicySnapshot) -> ReviewContext:
    return ReviewContext(
        system="Review carefully.",
        rules=(),
        agents_md=None,
        conventions=RepoConventions((), ()),
        pr_meta=PullRequestMeta(
            "PR", None, "u", "b", "main", (), 1, 1, 0, False, False, head_sha="head_sha_123"
        ),
        changed_files=(ChangedFile(_MAIN, "modified", (DiffLine(1, "added", "x = 1"),)),),
        omitted_files=(),
        policy_snapshot=snapshot,
    )


def _review_answer() -> str:
    body = {
        "findings": [
            {
                "path": _MAIN,
                "line": 1,
                "start_line": None,
                "severity": "critical",
                "category": "security",
                "title": "An issue",
                "body": "Issue on the line.",
                "suggestion": None,
                "confidence": 0.95,
                "rule_name": None,
                "evidence_refs": [
                    {"block_id": file_block_id(_MAIN), "start_line": 1, "end_line": 1}
                ],
            }
        ],
        "summary": {
            "problem": "One issue was found.",
            "done_well": "The change is small.",
            "effort": "none",
        },
    }
    return json.dumps(body)


def _candidate(candidate_id: str) -> CandidateFindingItem:
    return CandidateFindingItem(
        candidate_id=candidate_id,
        finding=ReviewFindingV2(
            path=_MAIN,
            line=1,
            start_line=None,
            severity="high",
            category="security",
            title="Unchecked value",
            body="The new assignment is unchecked.",
            suggestion=None,
            confidence=0.9,
            rule_name=".review/rules.md",
            evidence_refs=[EvidenceRef(block_id=file_block_id(_MAIN), start_line=1, end_line=1)],
        ),
    )


def _verifier_answer(candidate_id: str) -> str:
    return json.dumps(
        {
            "decisions": [
                {
                    "candidate_id": candidate_id,
                    "status": "supported",
                    "reason": "The assignment is visible on line 1.",
                    "evidence_refs": [
                        {"block_id": file_block_id(_MAIN), "start_line": 1, "end_line": 1}
                    ],
                    "requirement_refs": [],
                }
            ]
        }
    )


def _conventions_answer() -> str:
    return json.dumps(
        {
            "files": [{"path": "app/service.py", "relevance": "changed service"}],
            "key_patterns": ["a", "b", "c"],
            "recommendations": [
                f"Check {index} (from: standard/correctness)" for index in range(5)
            ],
        }
    )


def test_rerun_of_review_and_verifier_writes_no_llm_call_and_no_usage() -> None:
    asyncio.run(_rerun_review_and_verifier())


async def _rerun_review_and_verifier() -> None:
    events: list[str] = []
    transport = _StickyTransport(events)
    cache = _MemoryCache(events)
    ledger = _Ledger(events)
    trace = _Trace(events)
    manifests = _ManifestLog(events)
    clock = FakeClock(_CACHE_NOW)
    gateway = LlmGateway(
        LlmSettings(primary=_model("review-model", _Spec()), fallback=None),
        transport,
        ledger,
        trace,
        checkpoint=context_checkpoint,
        clock=clock,
        manifest_store=manifests,
        result_cache=cache,
    )
    run = RunCallContext(
        run_id=_CACHE_RUN,
        workspace_id=_CACHE_WORKSPACE,
        attempt=1,
        engine="fast",
        deadline=_CACHE_NOW + timedelta(hours=1),
        prompt_version_id=_PROMPT_A,
        repository_id=_REPO_A,
    )
    snapshot = _ready_snapshot(_REPO_A)
    context = _review_context(snapshot)
    rerun_id = UUID("00000000-0000-4000-8000-000000000318")
    rerun_context_run = replace(run, run_id=rerun_id)
    review = GatewayReviewModel(gateway, run, _NoMeta())
    review_rerun = GatewayReviewModel(gateway, rerun_context_run, _NoMeta())
    transport.answer = _review_answer()
    first_review = await review.draft_review(context=context)
    second_review = await review_rerun.draft_review(context=context)
    assert isinstance(first_review, ReviewReply)
    assert isinstance(second_review, ReviewReply)
    expected_findings = json.loads(_review_answer())["findings"]
    assert dict(second_review.output)["findings"] == expected_findings
    assert second_review.manifest.call_id != first_review.manifest.call_id
    assert review_rerun.last_result is not None
    assert review_rerun.last_result.calls == 0
    assert review_rerun.last_result.usage == ()
    assert review_rerun.last_result.accepted_call_id == first_review.manifest.call_id
    assert review_rerun.last_result.accepted_manifest == second_review.manifest
    assert review_rerun.last_result.accepted_manifest_id == manifests.manifest_ids[0]
    assert len(transport.requests) == 1
    assert len(ledger.events) == 1
    assert manifests.writes == 1
    assert events == [
        "get",
        "manifest",
        "http",
        "ledger",
        "llm.call",
        "set",
        "get",
        "llm.result_cache",
    ]

    builder = VerifierPromptBuilder()
    prompt_a, manifest_a = builder.build_verifier_prompt(
        candidates=(_candidate("c-1"),), context=context, call_id=uuid4()
    )
    prompt_b, manifest_b = builder.build_verifier_prompt(
        candidates=(_candidate("c-1"),), context=context, call_id=uuid4()
    )
    ids_b = re.findall(r'candidate_id="([^"]+)"', prompt_b.user)
    assert ids_b
    assert re.findall(r'candidate_id="([^"]+)"', prompt_a.user) == ids_b
    transport.answer = _verifier_answer(ids_b[0])
    verifier = GatewayVerifierModel(gateway, run)
    verifier_rerun = GatewayVerifierModel(gateway, rerun_context_run)
    first_pass = await verifier.verify(
        system_prompt=prompt_a.system,
        user_prompt=prompt_a.user,
        manifest=manifest_a,
        context=context,
    )
    second_pass = await verifier_rerun.verify(
        system_prompt=prompt_b.system,
        user_prompt=prompt_b.user,
        manifest=manifest_b,
        context=context,
    )
    assert first_pass.output == second_pass.output
    assert isinstance(second_pass.output, dict)
    decisions = cast(list[dict[str, Any]], second_pass.output["decisions"])
    assert [item["candidate_id"] for item in decisions] == ids_b
    assert second_pass.accepted_call_id == manifest_a.call_id
    assert second_pass.manifest_id == manifests.manifest_ids[1]
    assert len(transport.requests) == 2
    assert len(ledger.events) == 2
    assert manifests.writes == 2
    assert len(trace.records) == 2
    assert [action[0] for action in trace.actions] == [rerun_id, rerun_id]
    assert [action[1] for action in trace.actions] == ["llm.result_cache", "llm.result_cache"]
    review_hit, verifier_hit = trace.actions[0][2], trace.actions[1][2]
    assert review_hit["operation"] == "review"
    assert review_hit["cache"] == "hit"
    assert review_hit["source_run_id"] == str(_CACHE_RUN)
    assert review_hit["source_call_id"] == str(first_review.manifest.call_id)
    assert review_hit["source_manifest_id"] == str(manifests.manifest_ids[0])
    assert verifier_hit["operation"] == "verification"
    assert verifier_hit["source_run_id"] == str(_CACHE_RUN)
    assert verifier_hit["source_call_id"] == str(manifest_a.call_id)
    assert verifier_hit["source_manifest_id"] == str(manifests.manifest_ids[1])
    assert trace.actions[0][3] == {}
    assert trace.actions[1][3] == {}

    ledger.blocked = True
    third_review = await review.draft_review(context=context)
    ledger.blocked = False
    assert isinstance(third_review, ReviewReply)
    assert dict(third_review.output)["findings"] == dict(first_review.output)["findings"]
    assert len(transport.requests) == 2
    assert len(ledger.events) == 2

    gets_before = len(cache.gets)
    sets_before = len(cache.sets)
    calls_before = len(transport.requests)
    transport.answer = _conventions_answer()
    conventions_run = replace(run, run_id=UUID("00000000-0000-4000-8000-000000000319"))
    conventions = GatewayConventionsModel(gateway, conventions_run)
    request = ConventionsRequest("P", (), None, ("app/service.py",), (), {}, ("app/service.py",))
    await conventions.draft_conventions(request=request)
    await conventions.draft_conventions(request=request)
    assert len(cache.gets) == gets_before
    assert len(cache.sets) == sets_before
    assert len(transport.requests) == calls_before + 2
    assert len(ledger.events) == 4

    tight_spec = _Spec(repository_id=_REPO_A)
    tight = _Rig()
    tight.transport.answers.append('{"n": 1}')
    tight_gateway = tight.gateway(tight_spec, policy=GatewayPolicy(max_calls_per_attempt=1))
    await tight_gateway.generate(_task(tight_spec), _context(tight_spec))
    tight.ledger.blocked = True
    cached = await tight_gateway.generate(_task(tight_spec), _context(tight_spec))
    assert cached.output == {"n": 1}
    assert cached.calls == 0
    assert cached.usage == ()
    assert len(tight.transport.requests) == 1
    assert len(tight.ledger.events) == 1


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
    assert len(constructed.caches) == 1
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


@pytest.mark.parametrize("operation", ["review", "verification"])
def test_failed_source_run_misses_for_review_and_verification_and_overwrites_cache(
    caplog: pytest.LogCaptureFixture,
    operation: ReviewResultOperation,
) -> None:
    run_failed = UUID("00000000-0000-0000-0000-000000000701")
    run_rerun = UUID("00000000-0000-0000-0000-000000000702")
    states: dict[UUID, RunStatus] = {run_failed: RunStatus.RUNNING, run_rerun: RunStatus.RUNNING}

    async def read_state(run_id: UUID) -> RunStatus | None:
        return states.get(run_id)

    rig = _Rig()
    spec = _Spec(
        repository_id=_REPO_A,
        operation=operation,
        route="verifier" if operation == "verification" else "review",
        verifier_model="verifier-a" if operation == "verification" else None,
        schema_name="verifier_output" if operation == "verification" else "review_output",
    )
    rig.transport.answers.extend(['{"n": 1}', '{"n": 2}'])
    gw = rig.gateway(spec, source_run_state=read_state)
    task = _task(spec)
    primary_name = (
        spec.verifier_model
        if operation == "verification" and spec.verifier_model is not None
        else spec.model
    )
    key = gw._review_result_key(task, _context(spec, run_id=run_failed), _model(primary_name, spec))
    assert key is not None

    first = asyncio.run(gw.generate(task, _context(spec, run_id=run_failed)))
    assert first.output == {"n": 1}
    states[run_failed] = RunStatus.FAILED

    with caplog.at_level(logging.WARNING):
        rerun = asyncio.run(gw.generate(task, _context(spec, run_id=run_rerun)))

    assert rerun.output == {"n": 2}
    assert rerun.calls == 1
    assert len(rig.transport.requests) == 2
    assert [action[1] for action in rig.trace.actions] == []
    assert [record.call_no for _, record in rig.trace.records] == [1, 1]
    stored = rig.cache.values[key]
    assert stored["source"]["run_id"] == str(run_rerun)
    assert stored["answer"] == {"n": 2}
    messages = [
        r
        for r in caplog.records
        if getattr(r, "run_id", None) == str(run_rerun)
        and getattr(r, "source_run_id", None) == str(run_failed)
    ]
    assert messages
    assert str(run_rerun) in messages[0].getMessage()
    assert str(run_failed) in messages[0].getMessage()


@pytest.mark.parametrize(
    "state",
    [RunStatus.SUCCEEDED, RunStatus.CANCELLED, RunStatus.RUNNING, RunStatus.PUBLISHING],
)
def test_non_failed_source_run_states_keep_cache_hits(state: RunStatus) -> None:
    run_source = UUID("00000000-0000-0000-0000-000000000711")
    run_rerun = (
        run_source if state == RunStatus.RUNNING else UUID("00000000-0000-0000-0000-000000000712")
    )
    states: dict[UUID, RunStatus] = {run_source: RunStatus.RUNNING}

    async def read_state(run_id: UUID) -> RunStatus | None:
        return states.get(run_id)

    rig = _Rig()
    spec = _Spec(repository_id=_REPO_A, operation="review")
    rig.transport.answers.append('{"n": 7}')
    gw = rig.gateway(spec, source_run_state=read_state)
    task = _task(spec)

    first = asyncio.run(gw.generate(task, _context(spec, run_id=run_source)))
    assert first.output == {"n": 7}
    states[run_source] = state

    cached = asyncio.run(gw.generate(task, _context(spec, run_id=run_rerun)))
    assert cached.output == {"n": 7}
    assert cached.calls == 0
    assert len(rig.transport.requests) == 1
    assert [action[1] for action in rig.trace.actions] == ["llm.result_cache"]


@pytest.mark.parametrize("case", ["missing", "error"])
def test_missing_or_unreadable_source_run_misses_without_failing_run(
    caplog: pytest.LogCaptureFixture,
    case: str,
) -> None:
    run_source = UUID("00000000-0000-0000-0000-000000000721")
    run_rerun = UUID("00000000-0000-0000-0000-000000000722")
    lookup_active = False

    async def read_state(run_id: UUID) -> RunStatus | None:
        if not lookup_active:
            return RunStatus.RUNNING
        if case == "error":
            raise RuntimeError("pg unavailable")
        return None

    rig = _Rig()
    spec = _Spec(repository_id=_REPO_A, operation="review")
    rig.transport.answers.extend(['{"n": 10}', '{"n": 11}'])
    gw = rig.gateway(spec, source_run_state=read_state)
    task = _task(spec)

    first = asyncio.run(gw.generate(task, _context(spec, run_id=run_source)))
    assert first.output == {"n": 10}
    lookup_active = True

    with caplog.at_level(logging.WARNING):
        rerun = asyncio.run(gw.generate(task, _context(spec, run_id=run_rerun)))

    assert rerun.output == {"n": 11}
    assert rerun.calls == 1
    assert len(rig.transport.requests) == 2
    assert [action[1] for action in rig.trace.actions] == []
    messages = [
        r
        for r in caplog.records
        if getattr(r, "run_id", None) == str(run_rerun)
        and getattr(r, "source_run_id", None) == str(run_source)
    ]
    assert messages


def test_conventions_call_runs_only_call_checkpoints() -> None:
    checkpoints = 0

    async def counting_checkpoint(_context: RunCallContext) -> None:
        nonlocal checkpoints
        checkpoints += 1

    rig = _Rig()
    rig.transport.answers.append('{"n": 1}')
    spec = _Spec(repository_id=_REPO_A, operation="conventions")
    gw = LlmGateway(
        LlmSettings(primary=_model(spec.model, spec), fallback=None),
        rig.transport,
        rig.ledger,
        rig.trace,
        checkpoint=counting_checkpoint,
        clock=rig.clock,
        result_cache=rig.cache,
    )

    asyncio.run(gw.generate(_task(spec), _context(spec)))

    assert checkpoints == 3


def test_review_with_disabled_cache_runs_only_call_checkpoints() -> None:
    checkpoints = 0

    async def counting_checkpoint(_context: RunCallContext) -> None:
        nonlocal checkpoints
        checkpoints += 1

    rig = _Rig()
    rig.transport.answers.append('{"n": 2}')
    spec = _Spec(repository_id=_REPO_A, operation="review")
    gw = LlmGateway(
        LlmSettings(primary=_model(spec.model, spec), fallback=None),
        rig.transport,
        rig.ledger,
        rig.trace,
        checkpoint=counting_checkpoint,
        clock=rig.clock,
        result_cache=None,
    )

    asyncio.run(gw.generate(_task(spec), _context(spec)))

    assert checkpoints == 3


def test_cached_review_miss_and_hit_checkpoint_counts() -> None:
    checkpoints = 0

    async def counting_checkpoint(_context: RunCallContext) -> None:
        nonlocal checkpoints
        checkpoints += 1

    rig = _Rig()
    rig.transport.answers.append('{"n": 3}')
    spec = _Spec(repository_id=_REPO_A, operation="review")
    gw = LlmGateway(
        LlmSettings(primary=_model(spec.model, spec), fallback=None),
        rig.transport,
        rig.ledger,
        rig.trace,
        checkpoint=counting_checkpoint,
        clock=rig.clock,
        result_cache=rig.cache,
    )

    miss = asyncio.run(gw.generate(_task(spec), _context(spec)))
    assert miss.calls == 1
    assert checkpoints == 4

    checkpoints = 0
    hit = asyncio.run(gw.generate(_task(spec), _context(spec)))
    assert hit.calls == 0
    assert checkpoints == 1


def test_gateway_forwards_run_id_to_cache_get_and_set() -> None:
    run_a = UUID("00000000-0000-0000-0000-000000000801")
    run_b = UUID("00000000-0000-0000-0000-000000000802")
    rig = _Rig()
    spec = _Spec(repository_id=_REPO_A, operation="review")
    rig.transport.answers.append('{"n": 5}')
    gw = rig.gateway(spec)
    task = _task(spec)

    asyncio.run(gw.generate(task, _context(spec, run_id=run_a)))
    asyncio.run(gw.generate(task, _context(spec, run_id=run_b)))

    assert rig.cache.get_run_ids == [run_a, run_b]
    assert rig.cache.set_run_ids == [run_a]
