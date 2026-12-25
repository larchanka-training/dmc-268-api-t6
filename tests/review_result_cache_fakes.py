"""Shared identity and test doubles for review-result cache tests."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from app.modules.reviews.application.check_runs import RunProviderCheckpoint
from app.modules.reviews.application.policy_snapshot import PolicySnapshot
from app.modules.reviews.application.prompt_builder import PullRequestMeta
from app.modules.reviews.infrastructure.llm.settings import ModelPrice, ModelProfile
from app.modules.reviews.infrastructure.llm.transport import ChatMessage, ChatRequest, ChatResponse

_REPO_A = UUID("11111111-1111-1111-1111-111111111111")
_PROMPT_A = UUID("00000000-0000-4000-8000-000000000317")
_BASE_MESSAGES = (
    ChatMessage("system", "rules"),
    ChatMessage("user", "policy"),
    ChatMessage("user", "code"),
)


def _chat(request: ChatRequest, content: str) -> ChatResponse:
    return ChatResponse(
        raw={"choices": [{"message": {"content": content}}]},
        content=content,
        finish_reason="stop",
        model=request.profile.model,
        prompt_tokens=11,
        completion_tokens=7,
        cached_tokens=0,
        cost=None,
        cost_currency=None,
    )


class _QueueTransport:
    def __init__(self) -> None:
        self.answers: list[str | BaseException] = []
        self.requests: list[ChatRequest] = []

    async def complete(
        self, request: ChatRequest, *, checkpoint: RunProviderCheckpoint
    ) -> ChatResponse:
        await checkpoint()
        self.requests.append(request)
        if not self.answers:
            raise AssertionError("unexpected provider call")
        item = self.answers.pop(0)
        if isinstance(item, BaseException):
            raise item
        return _chat(request, item)


class _MemoryCache:
    def __init__(self, events: list[str] | None = None) -> None:
        self.values: dict[str, dict[str, Any]] = {}
        self.gets: list[str] = []
        self.sets: list[str] = []
        self.get_run_ids: list[UUID | None] = []
        self.set_run_ids: list[UUID | None] = []
        self.events = events

    async def get(self, key: str, *, run_id: UUID | None = None) -> dict[str, Any] | None:
        self.gets.append(key)
        self.get_run_ids.append(run_id)
        if self.events is not None:
            self.events.append("get")
        return self.values.get(key)

    async def set(self, key: str, value: dict[str, Any], *, run_id: UUID | None = None) -> None:
        self.sets.append(key)
        self.set_run_ids.append(run_id)
        if self.events is not None:
            self.events.append("set")
        self.values[key] = value


@dataclass(frozen=True)
class _Spec:
    messages: tuple[ChatMessage, ...] = _BASE_MESSAGES
    repository_id: UUID | None = None
    prompt_version_id: UUID | None = _PROMPT_A
    schema_name: str = "ReviewOutput"
    provider: str = "router"
    model: str = "review-model"
    context_window: int = 100_000
    max_output_tokens: int = 1_000
    chars_per_token: float = 3.0
    expensive: bool = False
    snapshot: PolicySnapshot | None = None
    operation: str = "review"
    route: Literal["review", "verifier"] = "review"
    verifier_model: str | None = None
    extra_body: Mapping[str, object] = field(default_factory=dict)


def _model(name: str, spec: _Spec) -> ModelProfile:
    price = (
        ModelPrice(Decimal("9"), Decimal("9"))
        if spec.expensive
        else ModelPrice(Decimal("1"), Decimal("1"))
    )
    return ModelProfile(
        provider=spec.provider,
        base_url="https://router.test/v1",
        model=name,
        context_window=spec.context_window,
        max_output_tokens=spec.max_output_tokens,
        price=price,
        chars_per_token=spec.chars_per_token,
        api_keys=("sk-test",),
        extra_body=spec.extra_body,
    )


class _NoMeta:
    async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta | None:
        return None
