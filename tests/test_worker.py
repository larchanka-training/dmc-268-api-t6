from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast
from uuid import UUID, uuid4

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pytest import MonkeyPatch
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import app.worker as worker
from app.bootstrap.code_index_worker import CodeIndexSettings
from app.modules.reviews.application.check_runs import RunProviderCheckpoint
from app.modules.reviews.application.conventions import (
    ConventionsRequest,
    RepositoryFile,
    RepositorySnapshot,
)
from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.policy_snapshot import PolicySnapshot
from app.modules.reviews.application.process_run import RunDiffProvider, RunVcsInput
from app.modules.reviews.application.prompt_builder import PullRequestMeta, ReviewContext
from app.modules.reviews.application.rag_index import RagReadiness
from app.modules.reviews.application.review_context import ContextStatus
from app.modules.reviews.application.review_ignore import parse_review_ignore
from app.modules.reviews.application.review_output import PublishedFinding
from app.modules.reviews.application.run_failures import RetryDelays
from app.modules.reviews.application.vcs_diff import (
    FetchVcsReviewInput,
    PullRequestLocator,
    VcsFile,
    VcsPullRequest,
)
from tests.github_run_source_fakes import BASE, HEAD, LOCATOR
from tests.github_vcs_payload_fakes import _pull_payload
from tests.policy_snapshot_fakes import make_policy_snapshot

_TEST_APP_PRIVATE_KEY_PEM = (
    rsa.generate_private_key(public_exponent=65537, key_size=2048)
    .private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    .decode("ascii")
)


def test_process_review_run_composes_repository_and_processor_from_a_shared_factory(
    monkeypatch: MonkeyPatch,
) -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000100")
    factory = cast(async_sessionmaker[AsyncSession], object())

    class Vcs:
        async def get_pull_request(
            self, locator: PullRequestLocator, *, checkpoint: RunProviderCheckpoint
        ) -> VcsPullRequest:
            await checkpoint()
            raise AssertionError("composition only")

        async def get_diff(
            self, pull_request: VcsPullRequest, *, checkpoint: RunProviderCheckpoint
        ) -> tuple[VcsFile, ...]:
            await checkpoint()
            raise AssertionError("composition only")

        async def get_blob(
            self, locator: PullRequestLocator, sha: str, *, checkpoint: RunProviderCheckpoint
        ) -> bytes:
            await checkpoint()
            raise AssertionError("composition only")

    vcs = Vcs()

    class Provider(RunDiffProvider):
        async def fetch_diff(self, *, code_change_id: UUID, head_sha: str) -> list[DiffSnapshot]:
            raise AssertionError("the composition test does not call the provider")

        async def fetch_file_content(
            self, *, code_change_id: UUID, head_sha: str, path: str
        ) -> str:
            raise AssertionError("the composition test does not call the provider")

        async def fetch_agents_md(self, repository_id: UUID) -> RepositorySnapshot:
            raise AssertionError("the composition test does not call the provider")

        async def fetch_tree(self, repository_id: UUID) -> tuple[RepositoryFile, ...]:
            raise AssertionError("the composition test does not call the provider")

        async def fetch_files(
            self, repository_id: UUID, paths: tuple[str, ...]
        ) -> tuple[RepositoryFile, ...]:
            raise AssertionError("the composition test does not call the provider")

        async def draft_conventions(
            self,
            *,
            request: ConventionsRequest,
        ) -> dict[str, object]:
            raise AssertionError("the composition test does not call the provider")

        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta | None:
            raise AssertionError("the composition test does not call the provider")

        async def draft_review(self, *, context: ReviewContext) -> dict[str, object]:
            raise AssertionError("the composition test does not call the provider")

        async def publish_review(
            self,
            *,
            commit_sha: str,
            body: str,
            findings: tuple[PublishedFinding, ...],
            idempotency_key: str,
        ) -> None:
            raise AssertionError("the composition test does not call the provider")

    class Repository:
        def __init__(
            self,
            received_factory: async_sessionmaker[AsyncSession],
            *,
            allow_unscoped: bool = False,
        ) -> None:
            assert received_factory is factory
            assert allow_unscoped is True

    class Processor:
        def __init__(
            self,
            repository: Repository,
            provider: Provider,
            cache: object,
            conventions: object,
            *,
            vcs_provider: Vcs,
            trace: object = None,
            uow_factory: object = None,
            context_stage: object = None,
            vcs_provider_selector: object = None,
        ) -> None:
            assert trace is None
            assert context_stage is None
            assert vcs_provider_selector is None
            assert isinstance(repository, Repository)
            assert isinstance(provider, Provider)
            assert cache is not None
            assert conventions is not None
            assert vcs_provider is vcs
            assert uow_factory is not None

    class Pipeline:
        def __init__(
            self,
            processor: Processor,
            repository: object,
            model: Provider,
            publisher: object,
            **options: object,
        ) -> None:
            assert isinstance(processor, Processor)
            assert repository is not None
            assert isinstance(model, Provider)
            assert publisher is not None

        async def execute(self, received_run_id: UUID) -> bool:
            assert received_run_id == run_id
            return True

    monkeypatch.setattr(worker, "SqlAlchemyRunRepository", Repository)
    monkeypatch.setattr(worker, "ReviewRunProcessor", Processor)
    monkeypatch.setattr(worker, "ExecuteReviewRun", Pipeline)

    assert asyncio.run(worker.process_review_run(run_id, Provider(), factory, vcs)) is True


def test_review_worker_disposes_its_single_engine_at_shutdown(monkeypatch: MonkeyPatch) -> None:
    class Provider(RunDiffProvider):
        async def fetch_diff(self, *, code_change_id: UUID, head_sha: str) -> list[DiffSnapshot]:
            raise AssertionError("the lifecycle test does not call the provider")

        async def fetch_file_content(
            self, *, code_change_id: UUID, head_sha: str, path: str
        ) -> str:
            raise AssertionError("the lifecycle test does not call the provider")

        async def fetch_agents_md(self, repository_id: UUID) -> RepositorySnapshot:
            raise AssertionError("the lifecycle test does not call the provider")

        async def fetch_tree(self, repository_id: UUID) -> tuple[RepositoryFile, ...]:
            raise AssertionError("the lifecycle test does not call the provider")

        async def fetch_files(
            self, repository_id: UUID, paths: tuple[str, ...]
        ) -> tuple[RepositoryFile, ...]:
            raise AssertionError("the lifecycle test does not call the provider")

        async def draft_conventions(
            self,
            *,
            request: ConventionsRequest,
        ) -> dict[str, object]:
            raise AssertionError("the lifecycle test does not call the provider")

        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta | None:
            raise AssertionError("the lifecycle test does not call the provider")

        async def draft_review(self, *, context: ReviewContext) -> dict[str, object]:
            raise AssertionError("the lifecycle test does not call the provider")

        async def publish_review(
            self,
            *,
            commit_sha: str,
            body: str,
            findings: tuple[PublishedFinding, ...],
            idempotency_key: str,
        ) -> None:
            raise AssertionError("the lifecycle test does not call the provider")

    class Engine:
        def __init__(self) -> None:
            self.disposed = False

        async def dispose(self) -> None:
            self.disposed = True

    engine = Engine()

    class Vcs:
        async def get_pull_request(
            self, locator: PullRequestLocator, *, checkpoint: RunProviderCheckpoint
        ) -> VcsPullRequest:
            await checkpoint()
            raise AssertionError("lifecycle only")

        async def get_diff(
            self, pull_request: VcsPullRequest, *, checkpoint: RunProviderCheckpoint
        ) -> tuple[VcsFile, ...]:
            await checkpoint()
            raise AssertionError("lifecycle only")

        async def get_blob(
            self, locator: PullRequestLocator, sha: str, *, checkpoint: RunProviderCheckpoint
        ) -> bytes:
            await checkpoint()
            raise AssertionError("lifecycle only")

    received: list[tuple[str, bool]] = []

    def create_engine(database_url: str, *, pool_pre_ping: bool) -> AsyncEngine:
        received.append((database_url, pool_pre_ping))
        return cast(AsyncEngine, engine)

    monkeypatch.setattr(worker, "create_async_engine", create_engine)

    async def use_worker() -> None:
        async with worker.review_worker(
            Provider(), database_url="postgresql+psycopg://test", vcs_provider=Vcs()
        ):
            assert engine.disposed is False

    asyncio.run(use_worker())

    assert received == [("postgresql+psycopg://test", True)]
    assert engine.disposed is True


def test_review_worker_starts_without_app_secrets_but_fails_run_closed(
    monkeypatch: MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_APP_ID", raising=False)
    monkeypatch.delenv("GITHUB_APP_PRIVATE_KEY", raising=False)

    class Engine:
        async def dispose(self) -> None:
            pass

    monkeypatch.setattr(
        worker,
        "create_async_engine",
        lambda database_url, *, pool_pre_ping: cast(AsyncEngine, Engine()),
    )

    async def exercise() -> None:
        async with worker.review_worker(
            cast(worker.ReviewWorkerProvider, object()),
            database_url="postgresql+psycopg://test",
        ) as instance:
            with pytest.raises(RuntimeError, match="GitHub VCS provider"):
                await instance.process_review_run(UUID("00000000-0000-0000-0000-000000000100"))

    asyncio.run(exercise())


_BASE_ENV = {"DATABASE_URL": "postgresql+psycopg://test", "RABBITMQ_URL": "amqp://test"}


def test_worker_settings_read_the_code_index_variables() -> None:
    settings = worker.WorkerSettings.from_environment(
        {**_BASE_ENV, "CODE_INDEX_MAX_CONCURRENT": "3"}
    )

    assert settings.code_index == CodeIndexSettings(max_concurrent=3)
    assert worker.WorkerSettings.from_environment(_BASE_ENV).code_index == CodeIndexSettings()
    with pytest.raises(ValueError, match="CODE_INDEX_SOFT_CUTOFF_SECONDS"):
        worker.WorkerSettings.from_environment(
            {**_BASE_ENV, "CODE_INDEX_SOFT_CUTOFF_SECONDS": "900"}
        )


class _IndexStopped(Exception):
    pass


def test_run_worker_consumes_index_repo_beside_the_review_queues(
    monkeypatch: MonkeyPatch,
) -> None:
    """AC1: the index consumer runs in the worker process, apart from the review consumers."""
    consumed: list[str] = []
    composed: dict[str, Any] = {}
    channels = SimpleNamespace(connection=object(), publisher=object())

    async def consumer_queue(name: str) -> str:
        return name

    channels.consumer_queue = consumer_queue

    @asynccontextmanager
    async def amqp_channels(url: str, delays: object) -> AsyncIterator[SimpleNamespace]:
        yield channels

    async def consume(queue: str, handle: Callable[[Any], Awaitable[None]]) -> None:
        consumed.append(queue)
        await asyncio.Event().wait()

    async def leader(*args: object, **kwargs: object) -> None:
        await asyncio.Event().wait()

    class IndexConsumer:
        # Taken by the leader's dispatch and reconcile; the leader does not run here.
        wakeups = object()
        sources = object()

        async def consume(self) -> None:
            while len(consumed) < 3:
                await asyncio.sleep(0)
            consumed.append("index.repo")
            raise _IndexStopped

    @asynccontextmanager
    async def index_consumer(
        settings: object,
        connection: object,
        session_factory: object,
        delays: object,
        transport: object = None,
    ) -> AsyncIterator[IndexConsumer]:
        composed.update(
            settings=settings,
            connection=connection,
            session_factory=session_factory,
            delays=delays,
            transport=transport,
        )
        yield IndexConsumer()

    async def wait_for_quiescence() -> None:
        return None

    process = SimpleNamespace(
        handle_run=SimpleNamespace(execute=None, wait_for_quiescence=wait_for_quiescence),
        handle_delivery=SimpleNamespace(execute=None),
        publish_review=SimpleNamespace(execute=None),
        leader_tick=None,
    )
    monkeypatch.setattr(worker, "amqp_channels", amqp_channels)
    monkeypatch.setattr(worker, "consume", consume)
    monkeypatch.setattr(worker, "run_as_leader", leader)
    monkeypatch.setattr(worker, "index_consumer", index_consumer)
    monkeypatch.setattr(worker, "compose_worker_process", lambda **kwargs: process)
    settings = worker.WorkerSettings.from_environment(_BASE_ENV)
    delays = RetryDelays(short=timedelta(seconds=1))
    transport = httpx.MockTransport(lambda request: httpx.Response(500))

    with pytest.raises(ExceptionGroup) as stopped:
        asyncio.run(worker.run_worker(settings, delays=delays, github_transport=transport))

    assert stopped.group_contains(_IndexStopped)
    assert consumed == ["review.run.fast", "review.publish", "review.simulation", "index.repo"]
    # SD §13: a SQL error of a job logs no bound parameters (paths, symbol names).
    session_factory = composed.pop("session_factory")
    assert isinstance(session_factory, async_sessionmaker)
    assert session_factory.kw["bind"].sync_engine.hide_parameters is True
    assert composed == {
        "settings": settings,
        "connection": channels.connection,
        "delays": delays,
        "transport": transport,
    }


def test_github_adapters_makes_exactly_one_compare_request_per_run(
    monkeypatch: MonkeyPatch,
) -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000100")
    repo_id = UUID("00000000-0000-0000-0000-000000000200")
    blob_sha = "a" * 40
    app_source = b"def greet() -> int:\n    return 1\n"
    app_patch = "@@ -1,2 +1,2 @@\n def greet() -> int:\n-    return 0\n+    return 1\n"
    snapshot = replace(
        make_policy_snapshot(),
        run_id=run_id,
        repository_id=repo_id,
        policy_base_sha=BASE,
        ignore_digest=parse_review_ignore(None).digest,
    )

    class Runs:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def get_run_vcs_input(self, received_run_id: UUID) -> RunVcsInput:
            assert received_run_id == run_id
            return RunVcsInput(uuid4(), repo_id, HEAD, BASE, LOCATOR)

        async def get_run_snapshots(self, received_run_id: UUID) -> list[DiffSnapshot]:
            assert received_run_id == run_id
            return [
                DiffSnapshot(
                    filename="src/app.py",
                    patch=app_patch,
                    blob_sha=blob_sha,
                    status="modified",
                    additions=1,
                    deletions=1,
                    changes=2,
                )
            ]

    class PolicyStore:
        async def get_snapshot(self, received_run_id: UUID) -> PolicySnapshot:
            assert received_run_id == run_id
            return snapshot

    class SnapshotUow:
        policy = PolicyStore()

        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> SnapshotUow:
            return self

        async def __aexit__(
            self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: object
        ) -> None:
            pass

    class ReviewIndexAccess:
        async def open_for_review(self, received_repo_id: UUID) -> RagReadiness:
            assert received_repo_id == repo_id
            return RagReadiness(enabled=False)

    class ReviewIndexUow:
        review_index = ReviewIndexAccess()

        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def __aenter__(self) -> ReviewIndexUow:
            return self

        async def __aexit__(
            self, exc_type: type[BaseException] | None, exc: BaseException | None, tb: object
        ) -> None:
            pass

        async def commit(self) -> None:
            pass

    monkeypatch.setattr(worker, "SqlAlchemyRunRepository", Runs)
    monkeypatch.setattr(worker, "SqlAlchemyPolicySnapshotUnitOfWork", SnapshotUow)
    monkeypatch.setattr(worker, "SqlAlchemyReviewIndexUnitOfWork", ReviewIndexUow)

    compare_requests: list[str] = []
    tree_requests: list[str] = []

    def github_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "/access_tokens" in path:
            return httpx.Response(
                201,
                json={
                    "token": "ghs_test",
                    "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                },
            )
        if "/compare" in path:
            compare_requests.append(path)
            return httpx.Response(200, json={"merge_base_commit": {"sha": "c" * 40}})
        if path.endswith("/commits"):
            return httpx.Response(200, json=[{"commit": {"message": "msg"}}])
        if path.endswith("/files"):
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": "src/app.py",
                        "status": "modified",
                        "sha": blob_sha,
                        "additions": 1,
                        "deletions": 1,
                        "changes": 2,
                        "patch": app_patch,
                    }
                ],
            )
        if path.endswith("/pulls/7"):
            return httpx.Response(200, json=_pull_payload(changed_files=1, head_sha=HEAD))
        if "/git/trees/" in path:
            tree_requests.append(path)
            return httpx.Response(
                200,
                json={
                    "truncated": False,
                    "tree": [{"path": "src/app.py", "type": "blob", "sha": blob_sha}],
                },
            )
        if path.endswith(f"/git/blobs/{blob_sha}"):
            return httpx.Response(
                200,
                json={
                    "sha": blob_sha,
                    "size": len(app_source),
                    "encoding": "base64",
                    "content": base64.b64encode(app_source).decode("ascii"),
                },
            )
        return httpx.Response(200, json={})

    async def checkpoint() -> None:
        pass

    env = {
        **_BASE_ENV,
        "GITHUB_APP_ID": "42",
        "GITHUB_APP_PRIVATE_KEY": _TEST_APP_PRIVATE_KEY_PEM,
        "GITHUB_API_URL": "https://api.github.test",
    }
    settings = worker.WorkerSettings.from_environment(env)
    factory = cast(async_sessionmaker[AsyncSession], object())

    async def exercise() -> httpx.AsyncClient:
        transport = httpx.MockTransport(github_handler)
        async with httpx.AsyncClient(
            base_url="https://api.github.test", transport=transport
        ) as client:
            adapters = worker.github_adapters(
                settings=settings,
                client=client,
                session_factory=factory,
                redis=None,
            )
            assert adapters is not None
            assert adapters.context_stage is not None
            fetched = await FetchVcsReviewInput(adapters.vcs, checkpoint=checkpoint).execute(
                LOCATOR, HEAD, BASE
            )
            assert len(fetched.files) == 1
            stage = adapters.context_stage(None, checkpoint)
            await stage.begin(run_id)
            payload = await stage.run(run_id)
            assert stage.diff_old_sha == "c" * 40
            assert payload is not None
            assert payload.status is not ContextStatus.ALL_CHANGES_IGNORED
            assert any(block.source.path == "src/app.py" for block in payload.blocks)
            run_source = adapters.run_source(run_id)
            await run_source.fetch_tree(repo_id)
            meta = await run_source.get_pull_request_meta(run_id)
            assert meta is not None
            assert meta.diff_old_sha is None
            return client

    client = asyncio.run(exercise())
    assert client.is_closed
    assert compare_requests == [f"/repos/octo/repo/compare/{BASE}...{HEAD}"]
    assert f"/repos/octo/repo/git/trees/{HEAD}" in tree_requests
    assert f"/repos/octo/repo/git/trees/{BASE}" in tree_requests


def test_compose_worker_passes_portal_run_url_to_store_review_output(
    monkeypatch: MonkeyPatch,
) -> None:
    """A missing or constant ``run_url`` must fail: the portal link is wired here (#170)."""
    from datetime import UTC, datetime

    from app.modules.reviews.application.handle_review_run import ClaimedAttempt
    from app.modules.reviews.application.process_run import RunVcsInput

    captured: dict[str, Any] = {}

    class Runs:
        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        async def get_run_vcs_input(self, received_run_id: UUID) -> RunVcsInput:
            assert received_run_id == run_id
            return RunVcsInput(
                UUID(int=4),
                UUID(int=5),
                "a" * 40,
                "b" * 40,
                PullRequestLocator(1, "team/repo", 7, "github", UUID(int=6), 1),
            )

    class RecordingStore:
        def __init__(self, *args: object, **kwargs: object) -> None:
            captured["run_url"] = kwargs["run_url"]

    async def stop_after_store(*args: object, **kwargs: object) -> bool:
        return True

    monkeypatch.setattr(worker, "SqlAlchemyRunRepository", Runs)
    monkeypatch.setattr(worker, "StoreReviewOutput", RecordingStore)
    monkeypatch.setattr(worker, "process_review_run", stop_after_store)
    settings = worker.WorkerSettings(
        database_url="unused",
        rabbitmq_url="unused",
        worker_id="worker-1",
        github_app_id="1",
        github_private_key="unused",
        github_api_url="https://api.github.test",
        portal_url="https://portal.test/",
        api_public_url=None,
    )
    github = worker.GitHubAdapters(
        vcs=cast(Any, object()),
        check_runs=cast(Any, object()),
        reviews=cast(Any, object()),
        eligibility=cast(Any, object()),
        run_source=lambda _run_id: cast(Any, None),
    )
    process = worker.compose_worker_process(
        settings=settings,
        session_factory=cast(async_sessionmaker[AsyncSession], object()),
        queue=cast(Any, object()),
        github=github,
        provider_factory=lambda _claimed: cast(Any, object()),
    )
    run_id = UUID("11111111-2222-3333-4444-555555555555")
    claimed = ClaimedAttempt(
        run_id=run_id,
        workspace_id=UUID("00000000-0000-0000-0000-000000000001"),
        attempt=1,
        engine="fast",
        deadline=datetime(2026, 10, 25, tzinfo=UTC),
        prompt_version_id=UUID("00000000-0000-0000-0000-000000000002"),
        rule_version_id=UUID("00000000-0000-0000-0000-000000000003"),
        worker_id="worker-1",
    )

    assert asyncio.run(process.handle_run._pipeline(claimed)) is True

    run_url = cast(Any, captured["run_url"])
    assert run_url(run_id) == f"https://portal.test/runs/{run_id}"


@pytest.mark.parametrize(("listing", "sizes"), [(False, True), (True, False)])
def test_actual_worker_source_forwarders_preserve_completeness_and_filter_files(
    listing: bool, sizes: bool
) -> None:
    from app.modules.reviews.application.conventions import (
        PolicyFilteredConventionsSource,
        RepositoryTreeResult,
        normalize_repository_tree,
    )
    from app.modules.reviews.application.handle_review_run import CheckpointedProvider
    from app.modules.reviews.infrastructure.provider_conventions import (
        ProviderRepositoryConventionsSource,
    )
    from tests.test_repo_conventions import REPOSITORY_ID, FakeSource

    class Source(FakeSource):
        async def fetch_tree(self, repository_id: UUID) -> RepositoryTreeResult:
            return RepositoryTreeResult(
                (RepositoryFile("src/app.py", 3), RepositoryFile("web/app.ts", 1)),
                listing,
                sizes,
                ("sizes_incomplete",),
            )

        async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta | None:
            return None

    async def checkpoint() -> None:
        raise AssertionError("tree forwarding does not add an LLM checkpoint")

    source = worker.AttemptReviewProvider(
        Source(), worker.UnconfiguredModel(), worker.UnconfiguredModel()
    )
    chain = PolicyFilteredConventionsSource(
        ProviderRepositoryConventionsSource(CheckpointedProvider(source, checkpoint)),
        lambda path: path.startswith("web/"),
    )
    result = normalize_repository_tree(asyncio.run(chain.fetch_tree(REPOSITORY_ID)))
    assert result.files == (RepositoryFile("src/app.py", 3),)
    assert (result.listing_complete, result.sizes_complete, result.incomplete_reasons) == (
        listing,
        sizes,
        ("sizes_incomplete",),
    )
