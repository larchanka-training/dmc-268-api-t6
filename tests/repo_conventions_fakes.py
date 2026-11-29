"""Shared fakes for repository conventions tests."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import TracebackType
from uuid import UUID

from app.modules.reviews.application.conventions import (
    CachedConventions,
    ConventionsFile,
    ConventionsRequest,
    RepositoryFile,
    RepositorySnapshot,
    RepositoryTreeInput,
)
from app.modules.reviews.infrastructure.llm.gateway import HeuristicTokenCounter

REPOSITORY_ID = UUID("00000000-0000-0000-0000-000000000501")
PROMPT_VERSION_ID = UUID("00000000-0000-0000-0000-000000000502")
RUN_ID = UUID("00000000-0000-0000-0000-000000000503")
SECOND_RUN_ID = UUID("00000000-0000-0000-0000-000000000504")
AGENTS_SHA = "a" * 40


def draft() -> dict[str, object]:
    return {
        "files": [{"path": "app/main.py", "relevance": "Application entrypoint."}],
        "key_patterns": ["Pattern one.", "Pattern two.", "Pattern three."],
        "recommendations": [
            "Recommendation one (from: standard/correctness)",
            "Recommendation two (from: standard/correctness)",
            "Recommendation three (from: standard/correctness)",
            "Recommendation four (from: standard/correctness)",
            "Recommendation five (from: standard/correctness)",
        ],
    }


@dataclass
class FakeSource:
    calls: list[str] = field(default_factory=list)

    async def fetch_agents_md(self, repository_id: UUID) -> RepositorySnapshot:
        assert repository_id == REPOSITORY_ID
        self.calls.append("agents")
        return RepositorySnapshot(content="Always use uv.", sha=AGENTS_SHA)

    async def fetch_tree(self, repository_id: UUID) -> RepositoryTreeInput:
        assert repository_id == REPOSITORY_ID
        self.calls.append("tree")
        return (
            RepositoryFile("app/main.py", 60),
            RepositoryFile("web/app.ts", 40),
            RepositoryFile("README.md", 100),
        )

    async def fetch_files(
        self, repository_id: UUID, paths: tuple[str, ...]
    ) -> tuple[RepositoryFile, ...]:
        assert repository_id == REPOSITORY_ID
        self.calls.append(f"files:{','.join(paths)}")
        return tuple(RepositoryFile(path, 10, content=f"content for {path}") for path in paths)


@dataclass
class FakeModel:
    result: dict[str, object]
    calls: list[ConventionsRequest] = field(default_factory=list)

    async def draft_conventions(
        self,
        *,
        request: ConventionsRequest,
    ) -> dict[str, object]:
        self.calls.append(request)
        return self.result


@dataclass
class FakeStore:
    cached: CachedConventions | None = None
    saved: list[CachedConventions] = field(default_factory=list)
    traces: list[tuple[UUID, tuple[ConventionsFile, ...]]] = field(default_factory=list)
    requested_keys: list[tuple[UUID, str | None, UUID]] = field(default_factory=list)
    requested_policy_keys: list[str | None] = field(default_factory=list)
    fail_on_save: bool = False

    async def get(
        self,
        repository_id: UUID,
        agents_md_sha: str | None,
        prompt_version_id: UUID,
        policy_key: str | None = None,
    ) -> CachedConventions | None:
        self.requested_keys.append((repository_id, agents_md_sha, prompt_version_id))
        self.requested_policy_keys.append(policy_key)
        if (
            self.cached is not None
            and self.cached.prompt_version_id == prompt_version_id
            and self.cached.policy_key == policy_key
        ):
            return self.cached
        return None

    async def save_and_record_trace(
        self,
        run_id: UUID,
        conventions: CachedConventions,
        trace_files: tuple[ConventionsFile, ...],
    ) -> CachedConventions:
        if self.fail_on_save:
            raise RuntimeError("trace write failed")
        saved = self.cached
        if saved is None or saved.prompt_version_id != conventions.prompt_version_id:
            self.saved.append(conventions)
            self.cached = conventions
            saved = conventions
        self.traces.append((run_id, trace_files))
        return saved


@dataclass
class FakeUnitOfWork:
    conventions: FakeStore
    commits: int = 0

    async def __aenter__(self) -> FakeUnitOfWork:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        self.commits += 1

    async def rollback(self) -> None:
        return None


@dataclass
class FakeUnitOfWorkFactory:
    store: FakeStore
    units: list[FakeUnitOfWork] = field(default_factory=list)

    def __call__(self) -> FakeUnitOfWork:
        unit = FakeUnitOfWork(self.store)
        self.units.append(unit)
        return unit


class RecordingGateway:
    def __init__(self) -> None:
        self.tasks: list[object] = []

    def max_prompt_tokens(self, engine: object = None) -> int:
        return 4000

    def call_timeout_s(self, engine: object = None) -> float:
        return 90.0

    def token_counter(self) -> HeuristicTokenCounter:
        return HeuristicTokenCounter(3.0)

    async def generate(self, task: object, run: object) -> object:
        self.tasks.append(task)
        return object()
