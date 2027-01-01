"""Review-worker composition root and process entrypoint.

Run as a separate process with ``uv run python -m app.worker``: it declares the
RabbitMQ topology, consumes ``review.run.fast``, ``review.publish``,
``review.simulation`` and ``index.repo`` (prefetch 1 each) and runs the leader loop
(no-CI sweep, outbox replay and the graph index's TTL purge and garbage collection).
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import sys
import time
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.bootstrap.bitbucket_reviews import BitbucketReviewWorkerResources
from app.bootstrap.code_index_worker import (
    CodeIndexSettings,
    index_consumer,
    index_leader_tasks,
)
from app.bootstrap.gitlab_reviews import (
    GitLabReviewWorkerResources,
    build_gitlab_review_worker_resources,
)
from app.bootstrap.llm_gateway import build_gateway, build_simulation_gateway
from app.bootstrap.rules_simulation import build_execute_rules_simulation
from app.bootstrap.run_data_retention import (
    RunDataRetentionSettings,
    run_data_retention_scheduled_task,
)
from app.bootstrap.worker_shutdown import (
    finish_cleanup,
    run_background,
    run_with_signals,
    stop_during_startup,
    supervise_shutdown,
)
from app.common.application.leader_tasks import LeaderTasks, ScheduledTask
from app.common.infrastructure.db.leader import WORKER_LEADER_LOCK, run_as_leader
from app.common.infrastructure.heartbeat import beat, heartbeat_file, reset
from app.common.infrastructure.telemetry import (
    configure_logging,
    configure_tracing,
    shutdown_tracing,
)
from app.modules.code_index.infrastructure.graph_retriever import SqlAlchemyGraphRetriever
from app.modules.code_index.infrastructure.review_index import SqlAlchemyReviewIndexUnitOfWork
from app.modules.integrations.bitbucket.infrastructure.credential_cipher import (
    BitbucketCredentialCipher,
    optional_bitbucket_cipher_from_environment,
)
from app.modules.integrations.gitlab.infrastructure.settings import (
    GitLabRuntimeSettings,
    GitLabSettingsError,
)
from app.modules.integrations.webhooks.infrastructure.github_installation_tree_provider import (
    GitHubAppInstallationAccessTokenProvider,
    InMemoryInstallationAccessTokenCache,
)
from app.modules.integrations.webhooks.infrastructure.redis_installation_token_cache import (
    installation_token_cache,
)
from app.modules.reviews.application.change_summary import ChangeSummaryModel
from app.modules.reviews.application.check_runs import CheckRunGateway, RunProviderCheckpoint
from app.modules.reviews.application.conventions import (
    ConventionsModel,
    ConventionsRequest,
    GenerateRepoConventions,
    PolicyFilteredConventionsSource,
    RepositoryConventionsSource,
    RepositoryFile,
    RepositorySnapshot,
    RepositoryTreeInput,
)
from app.modules.reviews.application.determine_ci_eligibility import (
    CiEligibility,
    DetermineCiEligibility,
)
from app.modules.reviews.application.execute_review import (
    ExecuteReviewRun,
    PullRequestMetaSource,
    ReviewModel,
    ReviewPromptRepository,
    ReviewReply,
    ReviewRunPublisher,
)
from app.modules.reviews.application.get_run_diff import DiffSnapshot
from app.modules.reviews.application.handle_review_run import (
    AttemptCheckpoint,
    CheckpointedProvider,
    ClaimedAttempt,
    HandleReviewRun,
    ProviderStatusNotifiers,
)
from app.modules.reviews.application.llm import RunCallContext
from app.modules.reviews.application.policy_documents import (
    PolicyDocumentSource,
    PolicyTreeEntry,
)
from app.modules.reviews.application.policy_snapshot import ExecutionProfile
from app.modules.reviews.application.pr_description_badge import InsertPrDescriptionBadge
from app.modules.reviews.application.prepare_policy_snapshot import PreparePolicySnapshot
from app.modules.reviews.application.process_run import (
    ReviewRunProcessor,
    RunDiffProvider,
    RunVcsInput,
)
from app.modules.reviews.application.prompt_budget import LegacyTokenCounter
from app.modules.reviews.application.prompt_builder import PullRequestMeta, ReviewContext
from app.modules.reviews.application.publish_cancellation_signals import (
    PublishCancellationSignals,
)
from app.modules.reviews.application.publish_run_review import (
    GitLabDiscussionGateway,
    PublishRunReview,
    PullRequestReviewGateway,
)
from app.modules.reviews.application.queue_messages import ReviewPublishQueue, RunRetryQueue
from app.modules.reviews.application.rag_context import CachedBlobSource
from app.modules.reviews.application.rag_index import OpenReviewIndex
from app.modules.reviews.application.reflection_pass import ReflectionPass
from app.modules.reviews.application.review_context import BuildReviewContext
from app.modules.reviews.application.review_context_stage import (
    ReviewContextStage,
)
from app.modules.reviews.application.review_output import (
    PublishedFinding,
    PublishReviewOutput,
    ReviewProvider,
)
from app.modules.reviews.application.run_delivery import HandleRunDelivery
from app.modules.reviews.application.run_failures import (
    FAST_ATTEMPT_DEADLINE,
    HEARTBEAT_INTERVAL,
    RetryDelays,
    RunCancelled,
    RunFailure,
)
from app.modules.reviews.application.run_trace import ContextTrace, TransactionalRunTrace
from app.modules.reviews.application.store_review_output import (
    AcceptedReviewCheckpoint,
    StoreReviewOutput,
)
from app.modules.reviews.application.sweep_no_ci import SweepNoCi
from app.modules.reviews.application.try_enqueue_webhook_run import (
    EligibilityChecker,
    RunMessagePublisher,
    TryEnqueueWebhookRun,
)
from app.modules.reviews.application.vcs_diff import (
    PullRequestLocator,
    VcsProvider,
    VcsProviderSelector,
    _is_generated,
)
from app.modules.reviews.infrastructure.amqp import (
    PUBLISH_QUEUE,
    SIMULATION_QUEUE,
    AmqpChannels,
    amqp_channels,
    consume,
    handle_publish_delivery,
    handle_run_delivery,
    handle_simulation_delivery,
)
from app.modules.reviews.infrastructure.amqp import run_queue as run_queue_name
from app.modules.reviews.infrastructure.bitbucket_ci import BitbucketStatusReconciler
from app.modules.reviews.infrastructure.blob_cache import SqlAlchemyBlobCache
from app.modules.reviews.infrastructure.branch_selection_rule import (
    SqlAlchemyBranchSelectionRule,
)
from app.modules.reviews.infrastructure.ci_eligibility_candidates import (
    SqlAlchemyEligibilityCandidateStore,
)
from app.modules.reviews.infrastructure.claim_syntax import TreeSitterClaimSyntaxInspector
from app.modules.reviews.infrastructure.conventions_unit_of_work import (
    SqlAlchemyRepositoryConventionsUnitOfWork,
)
from app.modules.reviews.infrastructure.github_ci import HttpGitHubCurrentHeadCiProvider
from app.modules.reviews.infrastructure.github_policy_source import GitHubPolicyDocumentSource
from app.modules.reviews.infrastructure.github_pr_body import GitHubPullRequestBody
from app.modules.reviews.infrastructure.github_pull_request_projection import (
    SqlAlchemyPullRequestProjectionUnitOfWork,
)
from app.modules.reviews.infrastructure.github_review_publication import (
    GitHubCheckRunGateway,
    GitHubPullRequestReviewGateway,
)
from app.modules.reviews.infrastructure.github_revision_source import GitHubRevisionSource
from app.modules.reviews.infrastructure.github_run_source import GitHubRunSource
from app.modules.reviews.infrastructure.github_vcs import (
    HttpGitHubVcsProvider,
    InstallationTokenProvider,
)
from app.modules.reviews.infrastructure.gitlab_skip_notes import (
    SqlAlchemyGitLabSkipNotePublisher,
)
from app.modules.reviews.infrastructure.llm.ecb_fx import EcbFxQuoteCache, EcbFxRateAdapter
from app.modules.reviews.infrastructure.llm.gateway import LlmGateway
from app.modules.reviews.infrastructure.llm.models import (
    GatewayChangeSummaryModel,
    GatewayConventionsModel,
    GatewayReviewModel,
    GatewayVerifierModel,
)
from app.modules.reviews.infrastructure.llm.settings import LlmSettings
from app.modules.reviews.infrastructure.no_ci_sweep_candidates import (
    SqlAlchemySweepNoCiUnitOfWork,
)
from app.modules.reviews.infrastructure.policy_snapshot_unit_of_work import (
    UNPINNED_EXECUTION_PROFILE,
    SqlAlchemyPolicySnapshotUnitOfWork,
)
from app.modules.reviews.infrastructure.pr_description_badge_queries import (
    SqlAlchemyPrDescriptionBadgeTargets,
)
from app.modules.reviews.infrastructure.provider_conventions import (
    ProviderConventionsModel,
    ProviderRepositoryConventionsSource,
    ReviewConventionsProvider,
)
from app.modules.reviews.infrastructure.redis_context_cache import (
    RedisAstFactsCache,
    RedisLike,
    RedisTreeCache,
)
from app.modules.reviews.infrastructure.redis_ecb_fx_store import RedisFxQuoteStore
from app.modules.reviews.infrastructure.redis_review_result_cache import (
    REVIEW_RESULT_CACHE_SOCKET_TIMEOUT_SECONDS,
    RedisReviewResultCache,
)
from app.modules.reviews.infrastructure.review_output_unit_of_work import (
    SqlAlchemyReviewOutputUnitOfWork,
)
from app.modules.reviews.infrastructure.review_prompt_repository import (
    SqlAlchemyReviewPromptRepository,
)
from app.modules.reviews.infrastructure.run_delivery import SqlAlchemyRunDeliveryReader
from app.modules.reviews.infrastructure.run_lifecycle_store import (
    SqlAlchemyRunLifecycleUnitOfWork,
    SqlAlchemyRunTraceUnitOfWork,
)
from app.modules.reviews.infrastructure.run_processing_unit_of_work import (
    SqlAlchemyRunProcessingUnitOfWork,
)
from app.modules.reviews.infrastructure.run_repository import SqlAlchemyRunRepository
from app.modules.reviews.infrastructure.subprocess_source_parser import SubprocessSourceParser
from app.modules.reviews.infrastructure.vcs_failures import ClassifiedVcsProvider
from app.modules.reviews.infrastructure.webhook_runs import SqlAlchemyWebhookRunUnitOfWork

_LOGGER = logging.getLogger(__name__)


class ReviewWorkerProvider(
    RunDiffProvider, ReviewConventionsProvider, ReviewModel, ReviewProvider, Protocol
):
    """All provider calls required by the ordinary review-worker pipeline."""


class InlineReviewPublisher:
    """The legacy inline worker has no durable snapshot checkpoint or final plan."""

    def __init__(self, publisher: PublishReviewOutput) -> None:
        self._publisher = publisher

    async def execute(self, run_id: UUID, raw_output: Mapping[str, object] | str | bytes) -> bool:
        return await self._publisher.execute(run_id, raw_output)

    async def resume_finalized(self, run_id: UUID) -> None:
        return None

    async def load_accepted_output(self, run_id: UUID) -> AcceptedReviewCheckpoint | None:
        return None

    async def checkpoint_candidates(self, *args: object, **kwargs: object) -> bool:
        raise RunFailure("internal_error", "Inline review has no candidate checkpoint")


async def process_review_run(
    run_id: UUID,
    provider: ReviewWorkerProvider,
    session_factory: async_sessionmaker[AsyncSession],
    vcs_provider: VcsProvider,
    *,
    output: ReviewRunPublisher | None = None,
    trace: TransactionalRunTrace | None = None,
    context_stage: ReviewContextStage | None = None,
    reflection_pass: ReflectionPass | None = None,
    vcs_provider_selector: VcsProviderSelector | None = None,
    change_summary: ChangeSummaryModel | None = None,
) -> bool:
    """Process one run using the worker's already-created database pool.

    The queue worker passes ``output`` (store and hand over to ``review.publish``) and
    ``trace`` (``run_actions`` steps); without them the answer is published inline.
    ``reflection_pass`` verifies a snapshot-path review; a legacy run never calls it, nor
    ``change_summary``, the agent that describes the change after the verifier (#316).
    """

    repository = SqlAlchemyRunRepository(session_factory, allow_unscoped=True)
    blob_cache = SqlAlchemyBlobCache(session_factory)
    conventions_source: RepositoryConventionsSource = ProviderRepositoryConventionsSource(provider)
    if context_stage is not None:
        # The ignore policy applies to what the conventions model is shown as well.
        conventions_source = PolicyFilteredConventionsSource(
            conventions_source, context_stage.excluded
        )
    conventions = GenerateRepoConventions(
        conventions_source,
        ProviderConventionsModel(provider),
        lambda: SqlAlchemyRepositoryConventionsUnitOfWork(session_factory),
    )
    processor = ReviewRunProcessor(
        repository,
        provider,
        blob_cache,
        conventions,
        vcs_provider=vcs_provider,
        vcs_provider_selector=vcs_provider_selector,
        trace=trace,
        uow_factory=lambda: SqlAlchemyRunProcessingUnitOfWork(session_factory),
        context_stage=context_stage,
    )
    publisher: ReviewRunPublisher = output or InlineReviewPublisher(
        PublishReviewOutput(
            lambda: SqlAlchemyReviewOutputUnitOfWork(session_factory),
            provider,
            parser=SubprocessSourceParser(),
        )
    )
    prompts: ReviewPromptRepository = SqlAlchemyReviewPromptRepository(session_factory)
    claim_syntax = TreeSitterClaimSyntaxInspector()
    if context_stage is None:
        # A caller without GitHub App adapters: the run is composed without the stage.
        return await ExecuteReviewRun(
            processor,
            prompts,
            provider,
            publisher,
            reflection_pass=reflection_pass,
            change_summary=change_summary,
            claim_syntax=claim_syntax,
        ).execute(run_id)
    return await ExecuteReviewRun(
        processor,
        prompts,
        provider,
        publisher,
        context_filter=context_stage,
        reflection_pass=reflection_pass,
        change_summary=change_summary,
        claim_syntax=claim_syntax,
    ).execute(run_id)


class ReviewWorker:
    def __init__(
        self,
        provider: ReviewWorkerProvider,
        session_factory: async_sessionmaker[AsyncSession],
        engine: AsyncEngine,
        vcs_provider: VcsProvider | None,
    ) -> None:
        self._provider = provider
        self._session_factory = session_factory
        self._engine = engine
        self._vcs_provider = vcs_provider

    async def process_review_run(self, run_id: UUID) -> bool:
        if self._vcs_provider is None:
            raise RuntimeError("GitHub VCS provider is unavailable for review processing")
        return await process_review_run(
            run_id, self._provider, self._session_factory, self._vcs_provider
        )

    async def aclose(self) -> None:
        await self._engine.dispose()


@asynccontextmanager
async def review_worker(
    provider: ReviewWorkerProvider,
    database_url: str | None = None,
    *,
    vcs_provider: VcsProvider | None = None,
) -> AsyncIterator[ReviewWorker]:
    """Compose a worker once and dispose its pool during worker shutdown."""

    url = database_url or os.environ.get("DATABASE_URL")
    if url is None:
        raise RuntimeError("DATABASE_URL must be configured to process a review run")
    async with AsyncExitStack() as stack:
        if vcs_provider is None:
            app_id = os.environ.get("GITHUB_APP_ID")
            private_key = os.environ.get("GITHUB_APP_PRIVATE_KEY")
            if app_id and private_key:
                client = await stack.enter_async_context(
                    httpx.AsyncClient(
                        base_url=os.environ.get("GITHUB_API_URL", "https://api.github.com"),
                        timeout=10.0,
                    )
                )
                tokens = GitHubAppInstallationAccessTokenProvider(
                    client=client,
                    app_id=app_id,
                    private_key=private_key,
                    cache=InMemoryInstallationAccessTokenCache(now=time.time),
                    now=time.time,
                )
                vcs_provider = HttpGitHubVcsProvider(client=client, token_provider=tokens)
            else:
                _LOGGER.warning("GitHub VCS provider is unavailable; review runs will fail closed")
        engine = create_async_engine(url, pool_pre_ping=True)
        worker = ReviewWorker(
            provider, async_sessionmaker(engine, expire_on_commit=False), engine, vcs_provider
        )
        try:
            yield worker
        finally:
            await worker.aclose()


LLM_NOT_CONFIGURED = (
    "the LLM gateway is not configured: set LLM_MODEL and LLM_API_KEYS "
    "(or LLM_BASE_URL for a self-hosted model)"
)


class UnconfiguredModel:
    """Model calls of a worker started without ``LLM_*``: the Run fails and says why."""

    async def draft_conventions(self, *, request: ConventionsRequest) -> Mapping[str, object]:
        raise RunFailure("llm_unavailable", LLM_NOT_CONFIGURED)

    async def draft_review(self, *, context: ReviewContext) -> Mapping[str, object] | str | bytes:
        raise RunFailure("llm_unavailable", LLM_NOT_CONFIGURED)


class AttemptRepositorySource(RepositoryConventionsSource, PullRequestMetaSource, Protocol):
    """The repository capabilities consumed by one worker attempt."""


class AttemptReviewProvider:
    """One attempt's provider: GitHub reads of the Run plus the models for the attempt."""

    def __init__(
        self,
        source: AttemptRepositorySource,
        conventions: ConventionsModel,
        review: GatewayReviewModel | UnconfiguredModel,
        reflection_pass: ReflectionPass | None = None,
        change_summary: ChangeSummaryModel | None = None,
    ) -> None:
        self._source = source
        self._conventions = conventions
        self._review = review
        self._reflection_pass = reflection_pass
        self._change_summary = change_summary

    @property
    def reflection_pass(self) -> ReflectionPass | None:
        """The attempt's verifier (R14); None on a worker without ``LLM_*``."""
        return self._reflection_pass

    @property
    def change_summary(self) -> ChangeSummaryModel | None:
        """The attempt's change summary agent (#316); None on a worker without ``LLM_*``."""
        return self._change_summary

    async def fetch_diff(self, *, code_change_id: UUID, head_sha: str) -> list[DiffSnapshot]:
        raise RuntimeError("the worker reads the diff through its VcsProvider")

    async def fetch_file_content(self, *, code_change_id: UUID, head_sha: str, path: str) -> str:
        raise RuntimeError("the worker reads files through its VcsProvider")

    async def fetch_agents_md(self, repository_id: UUID) -> RepositorySnapshot:
        return await self._source.fetch_agents_md(repository_id)

    async def fetch_tree(self, repository_id: UUID) -> RepositoryTreeInput:
        return await self._source.fetch_tree(repository_id)

    async def fetch_files(
        self, repository_id: UUID, paths: tuple[str, ...]
    ) -> tuple[RepositoryFile, ...]:
        return await self._source.fetch_files(repository_id, paths)

    async def draft_conventions(self, *, request: ConventionsRequest) -> Mapping[str, object]:
        return await self._conventions.draft_conventions(request=request)

    async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta | None:
        return await self._source.get_pull_request_meta(run_id)

    async def draft_review(
        self, *, context: ReviewContext
    ) -> Mapping[str, object] | str | bytes | ReviewReply:
        return await self._review.draft_review(context=context)

    async def publish_review(
        self,
        *,
        commit_sha: str,
        body: str,
        findings: tuple[PublishedFinding, ...],
        idempotency_key: str,
    ) -> None:
        raise RuntimeError("the review is published by the review.publish consumer")


type ProviderFactory = Callable[[ClaimedAttempt], ReviewWorkerProvider]


def _validated_portal_url(value: str | None) -> str | None:
    return _validated_http_base_url(value, "PORTAL_URL")


def _validated_http_base_url(value: str | None, name: str) -> str | None:
    if not value:
        return None
    error = f"{name} must be a valid absolute HTTP(S) base URL"
    # urlsplit strips some raw whitespace/control characters before parsing.
    if any(mark in value for mark in "\\?#") or any(
        not char.isprintable() or char == " " for char in value
    ):
        raise RuntimeError(error)
    try:
        parsed = urlsplit(value)
        valid = (
            parsed.scheme.lower() in {"http", "https"}
            and bool(parsed.hostname)
            and parsed.username is None
            and parsed.password is None
            # urlsplit treats an explicitly empty port as absent.
            and not parsed.netloc.endswith(":")
        )
        # Accessing port validates numeric syntax and the allowed range.
        port = parsed.port
    except ValueError:
        # Parser diagnostics may contain the supplied value, including credentials.
        raise RuntimeError(error) from None
    if not valid or port == 0:
        raise RuntimeError(error)
    return value


@dataclass(frozen=True)
class WorkerSettings:
    database_url: str
    rabbitmq_url: str
    worker_id: str
    github_app_id: str | None
    github_private_key: str | None
    github_api_url: str
    portal_url: str | None
    api_public_url: str | None
    github_bot_login: str | None = None
    heartbeat_file: Path | None = None
    llm: LlmSettings | None = None
    redis_url: str | None = None
    code_index: CodeIndexSettings = CodeIndexSettings()
    run_data_retention: RunDataRetentionSettings = RunDataRetentionSettings()
    gitlab: GitLabRuntimeSettings | None = field(default=None, repr=False)
    bitbucket_cipher: BitbucketCredentialCipher | None = field(default=None, repr=False)

    @property
    def github_app_configured(self) -> bool:
        return bool(self.github_app_id and self.github_private_key)

    @classmethod
    def from_environment(cls, env: Mapping[str, str]) -> WorkerSettings:
        def required(name: str) -> str:
            value = env.get(name)
            if not value:
                raise RuntimeError(f"{name} is required for the review worker")
            return value

        database_url = required("DATABASE_URL")
        rabbitmq_url = required("RABBITMQ_URL")
        portal_url = _validated_portal_url(env.get("PORTAL_URL"))
        llm = LlmSettings.from_env(env) if env.get("LLM_MODEL") else None

        try:
            gitlab = GitLabRuntimeSettings.optional_from_environment(env)
        except GitLabSettingsError:
            raise RuntimeError("GitLab review worker configuration is invalid") from None
        try:
            bitbucket_cipher = optional_bitbucket_cipher_from_environment(env)
        except ValueError:
            raise RuntimeError("Bitbucket review worker configuration is invalid") from None

        return cls(
            database_url=database_url,
            rabbitmq_url=rabbitmq_url,
            worker_id=env.get("WORKER_ID") or f"{socket.gethostname()}:{os.getpid()}",
            github_app_id=env.get("GITHUB_APP_ID") or None,
            github_private_key=env.get("GITHUB_APP_PRIVATE_KEY") or None,
            github_bot_login=env.get("GITHUB_APP_BOT_LOGIN") or None,
            github_api_url=env.get("GITHUB_API_URL", "https://api.github.com"),
            portal_url=portal_url,
            api_public_url=_validated_http_base_url(env.get("API_PUBLIC_URL"), "API_PUBLIC_URL"),
            heartbeat_file=heartbeat_file(env),
            # Partly set LLM_* fails the start; none at all starts with a warning.
            llm=llm,
            gitlab=gitlab,
            bitbucket_cipher=bitbucket_cipher,
            # Optional: the cache of AST facts and file trees of the context stage.
            redis_url=env.get("REDIS_URL") or None,
            code_index=CodeIndexSettings.from_environment(env),
            run_data_retention=RunDataRetentionSettings.from_environment(env),
        )


def run_url_factory(portal_url: str | None) -> Callable[[UUID], str | None]:
    if not portal_url:
        return lambda _: None
    base = portal_url.rstrip("/")
    return lambda run_id: f"{base}/runs/{run_id}"


class _EligibilityUnavailable:
    async def execute(
        self,
        code_change_id: UUID,
        expected_head_sha: str,
        *,
        expected_installation_external_id: int | None = None,
    ) -> CiEligibility:
        raise RuntimeError("CI eligibility needs the GitHub App")


class WorkerQueue(RunMessagePublisher, RunRetryQueue, ReviewPublishQueue, Protocol):
    """All confirmed publications of the worker process."""


@dataclass(frozen=True)
class GitHubAdapters:
    vcs: VcsProvider
    check_runs: CheckRunGateway
    reviews: PullRequestReviewGateway
    eligibility: EligibilityChecker
    run_source: Callable[[UUID], GitHubRunSource]
    context_stage: (
        Callable[[ContextTrace | None, RunProviderCheckpoint], ReviewContextStage] | None
    ) = None
    pull_bodies: GitHubPullRequestBody | None = None


def execution_profile_of(llm: LlmSettings | None) -> ExecutionProfile:
    """The model settings of this worker that a policy snapshot fixes for its run (RFS §7.4)."""
    if llm is None:
        return UNPINNED_EXECUTION_PROFILE
    fallback = llm.fallback
    verifier, verifier_fallback = llm.verifier_route()
    return ExecutionProfile(
        profile_name="fast",
        review_model=llm.primary.model,
        verifier_model=verifier.model,
        fallback_review_model=None if fallback is None else fallback.model,
        fallback_verifier_model=None if verifier_fallback is None else verifier_fallback.model,
        primary_provider_route=llm.primary.provider,
        fallback_provider_route=None if fallback is None else fallback.provider,
        tokenizer_version="tokenizer/v1",
        counter_version="counter/v2",
        temperature="0.0",
        response_schema_version="review-output/v2",
        recovery_profile_version="recovery/v1",
        budget_profile_version="budget/v1",
    )


def review_context_stage_factory(
    *,
    client: httpx.AsyncClient,
    tokens: InstallationTokenProvider,
    vcs: HttpGitHubVcsProvider,
    runs: SqlAlchemyRunRepository,
    session_factory: async_sessionmaker[AsyncSession],
    redis: RedisLike | None,
    execution_profile: ExecutionProfile = UNPINNED_EXECUTION_PROFILE,
) -> Callable[[ContextTrace | None, RunProviderCheckpoint], ReviewContextStage]:
    """Compose the policy and context stage; every run gets its own parser."""

    def stage(trace: ContextTrace | None, checkpoint: RunProviderCheckpoint) -> ReviewContextStage:
        def context_builder(run: RunVcsInput) -> BuildReviewContext:
            source = GitHubRevisionSource(
                client=client,
                token_provider=tokens,
                vcs=vcs,
                locator=run.locator,
                checkpoint=checkpoint,
                tree_cache=None
                if redis is None
                else RedisTreeCache(redis, repository_id=run.repository_id),
            )
            return BuildReviewContext(
                source=source,
                parser=SubprocessSourceParser(),
                counter=LegacyTokenCounter(),
                cache=None
                if redis is None
                else RedisAstFactsCache(redis, repository_id=run.repository_id),
                builtin_excluded=_is_generated,
                # The RAG sources of the run, used only for a RAG plan: one blob reader
                # for the head and the base reads, through the shared blob cache.
                retriever=SqlAlchemyGraphRetriever(session_factory),
                rag_blobs=CachedBlobSource(
                    repository_id=run.repository_id,
                    source=source,
                    cache=SqlAlchemyBlobCache(session_factory),
                    uow_factory=partial(SqlAlchemyRunProcessingUnitOfWork, session_factory),
                ),
            )

        def _policy_source(run_id: UUID, policy_base_sha: str) -> PolicyDocumentSource:
            return _LazyPolicySource(
                runs=runs,
                run_id=run_id,
                build=lambda locator: GitHubPolicyDocumentSource(
                    client=client,
                    token_provider=tokens,
                    locator=locator,
                    policy_base_sha=policy_base_sha,
                    checkpoint=checkpoint,
                ),
            )

        return ReviewContextStage(
            runs=runs,
            checkpoint=checkpoint,
            # The diff of the attempt is mandatory: its read failures get run error codes.
            vcs=ClassifiedVcsProvider(vcs),
            merge_base=vcs,
            prepare_policy=PreparePolicySnapshot(
                uow_factory=lambda: SqlAlchemyPolicySnapshotUnitOfWork(
                    session_factory, execution_profile=execution_profile
                ),
                source_factory=lambda pins: _policy_source(pins.run_id, pins.policy_base_sha),
            ),
            context_builder=context_builder,
            trace=trace,
            builtin_excluded=_is_generated,
            rag=OpenReviewIndex(partial(SqlAlchemyReviewIndexUnitOfWork, session_factory)),
            payloads=trace,
        )

    return stage


class _LazyPolicySource:
    """Bind the policy source to the repository of its run on the first read."""

    def __init__(
        self,
        *,
        runs: SqlAlchemyRunRepository,
        run_id: UUID,
        build: Callable[[PullRequestLocator], PolicyDocumentSource],
    ) -> None:
        self._runs = runs
        self._run_id = run_id
        self._build = build
        self._source: PolicyDocumentSource | None = None

    async def _bound(self) -> PolicyDocumentSource:
        if self._source is None:
            run = await self._runs.get_run_vcs_input(self._run_id)
            if run is None:
                raise RunCancelled("installation_unavailable")
            self._source = self._build(run.locator)
        return self._source

    async def list_entries(self, tree_oid: str | None) -> Mapping[str, PolicyTreeEntry]:
        return await (await self._bound()).list_entries(tree_oid)

    async def read_blob(self, oid: str) -> bytes:
        return await (await self._bound()).read_blob(oid)


def review_gateway(
    settings: WorkerSettings, client: httpx.AsyncClient, tokens: InstallationTokenProvider
) -> GitHubPullRequestReviewGateway:
    """Build the GitHub review publication gateway bound to the configured bot login."""
    return GitHubPullRequestReviewGateway(
        client=client, token_provider=tokens, bot_login=settings.github_bot_login
    )


def github_adapters(
    settings: WorkerSettings,
    client: httpx.AsyncClient | None,
    session_factory: async_sessionmaker[AsyncSession],
    redis: RedisLike | None = None,
) -> GitHubAdapters | None:
    """GitHub App adapters, or ``None`` with a warning when the App is not configured."""
    if not settings.github_app_configured or client is None:
        _LOGGER.warning(
            "GITHUB_APP_ID or GITHUB_APP_PRIVATE_KEY is not set: the no-CI sweep and "
            "GitHub publication (reviews and check-runs) are disabled"
        )
        return None
    assert settings.github_app_id is not None and settings.github_private_key is not None
    tokens = GitHubAppInstallationAccessTokenProvider(
        client=client,
        app_id=settings.github_app_id,
        private_key=settings.github_private_key,
        cache=installation_token_cache(redis),
        now=time.time,
    )
    github_vcs = HttpGitHubVcsProvider(client=client, token_provider=tokens)
    vcs = ClassifiedVcsProvider(github_vcs)
    runs = SqlAlchemyRunRepository(session_factory, allow_unscoped=True)
    context_stage = review_context_stage_factory(
        client=client,
        tokens=tokens,
        vcs=github_vcs,
        runs=runs,
        session_factory=session_factory,
        redis=redis,
        execution_profile=execution_profile_of(settings.llm),
    )
    return GitHubAdapters(
        context_stage=context_stage,
        vcs=vcs,
        run_source=lambda run_id: GitHubRunSource(
            client=client,
            token_provider=tokens,
            vcs=vcs,
            runs=runs,
            run_id=run_id,
            conventions_from_base=True,
        ),
        check_runs=GitHubCheckRunGateway(client=client, token_provider=tokens),
        reviews=review_gateway(settings, client, tokens),
        pull_bodies=GitHubPullRequestBody(client=client, token_provider=tokens),
        eligibility=DetermineCiEligibility(
            candidates=SqlAlchemyEligibilityCandidateStore(session_factory),
            ci=HttpGitHubCurrentHeadCiProvider(client=client, token_provider=tokens),
            own_app_id=int(settings.github_app_id),
        ),
    )


def attempt_provider_factory(
    gateway: LlmGateway | None, github: GitHubAdapters | None
) -> ProviderFactory:
    """The production provider of each attempt: models bound to its ``RunCallContext``."""

    def factory(claimed: ClaimedAttempt) -> ReviewWorkerProvider:
        if github is None:
            raise RunFailure("github_forbidden", "the GitHub App is not configured")
        return attempt_model_provider(gateway, github.run_source(claimed.run_id), claimed)

    return factory


def attempt_model_provider(
    gateway: LlmGateway | None,
    source: AttemptRepositorySource,
    claimed: ClaimedAttempt,
) -> AttemptReviewProvider:
    if gateway is None:
        return AttemptReviewProvider(source, UnconfiguredModel(), UnconfiguredModel())
    run = RunCallContext(
        run_id=claimed.run_id,
        workspace_id=claimed.workspace_id,
        attempt=claimed.attempt,
        engine=claimed.engine,
        deadline=claimed.deadline,
        prompt_version_id=claimed.prompt_version_id,
        rule_version_id=claimed.rule_version_id,
        repository_id=claimed.repository_id,
    )
    return AttemptReviewProvider(
        source,
        GatewayConventionsModel(gateway, run),
        GatewayReviewModel(gateway, run, source),
        ReflectionPass(GatewayVerifierModel(gateway, run)),
        GatewayChangeSummaryModel(gateway, run),
    )


@dataclass(frozen=True)
class BoundVcsProviderSelector:
    expected_locator: PullRequestLocator
    provider: VcsProvider

    def select(self, locator: PullRequestLocator) -> VcsProvider | None:
        return self.provider if locator == self.expected_locator else None


@dataclass(frozen=True)
class WorkerProcess:
    """Everything the worker process runs; built without a broker connection for tests."""

    handle_run: HandleReviewRun
    handle_delivery: HandleRunDelivery
    publish_review: PublishRunReview
    enqueue: TryEnqueueWebhookRun
    sweep: SweepNoCi | None
    leader_tasks: LeaderTasks | None = None
    bitbucket_status_reconciler: BitbucketStatusReconciler | None = None

    async def leader_tick(self) -> None:
        failure: Exception | None = None
        try:
            if self.sweep is not None:
                await self.sweep.execute()
            await self.enqueue.replay_pending_publications()
        except Exception as error:
            failure = error
        # After the replay, even a failed one; the scheduled leader tasks never raise and share
        # one deadline, so they do not hold up the next tick for long (#143, #556). A
        # cancellation is not an `Exception`: it ends the tick before the scheduled tasks.
        if self.leader_tasks is not None:
            await self.leader_tasks.tick()
        if self.bitbucket_status_reconciler is not None:
            await self.bitbucket_status_reconciler.tick()
        if failure is not None:
            raise failure


def _provider_notifiers(
    lifecycle: Callable[[], SqlAlchemyRunLifecycleUnitOfWork],
    gitlab: GitLabReviewWorkerResources | None,
    bitbucket: BitbucketReviewWorkerResources | None,
) -> ProviderStatusNotifiers:
    return ProviderStatusNotifiers(
        bitbucket_statuses=bitbucket.statuses if bitbucket is not None else None,
        gitlab_skip_notes=(
            SqlAlchemyGitLabSkipNotePublisher(
                uow_factory=lifecycle, publications=gitlab.publications
            )
            if gitlab is not None
            else None
        ),
    )


def compose_worker_process(
    *,
    settings: WorkerSettings,
    session_factory: async_sessionmaker[AsyncSession],
    queue: WorkerQueue,
    github: GitHubAdapters | None,
    gitlab_reviews: GitLabDiscussionGateway | None = None,
    gitlab: GitLabReviewWorkerResources | None = None,
    bitbucket: BitbucketReviewWorkerResources | None = None,
    gateway: LlmGateway | None = None,
    provider_factory: ProviderFactory | None = None,
    delays: RetryDelays | None = None,
    attempt_deadline: timedelta = FAST_ATTEMPT_DEADLINE,
    heartbeat_interval: timedelta = HEARTBEAT_INTERVAL,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    leader_tasks: LeaderTasks | None = None,
) -> WorkerProcess:
    if gitlab is not None and gitlab_reviews is not None:
        raise ValueError("ambiguous GitLab publication resources")
    run_url = run_url_factory(settings.portal_url)
    lifecycle = partial(SqlAlchemyRunLifecycleUnitOfWork, session_factory)
    trace = TransactionalRunTrace(partial(SqlAlchemyRunTraceUnitOfWork, session_factory))
    pr_badges = (
        InsertPrDescriptionBadge(
            targets=SqlAlchemyPrDescriptionBadgeTargets(session_factory),
            github=github.pull_bodies,
            trace=trace,
            api_public_url=settings.api_public_url,
            now=now,
        )
        if github is not None and github.pull_bodies is not None
        else None
    )

    async def pipeline(claimed: ClaimedAttempt) -> bool:
        checkpoint = AttemptCheckpoint(lifecycle, claimed.run_id, claimed.deadline, now)
        expected = await SqlAlchemyRunRepository(
            session_factory, allow_unscoped=True
        ).get_run_vcs_input(claimed.run_id)
        if expected is None:
            raise RunCancelled("installation_unavailable")
        output = StoreReviewOutput(
            partial(SqlAlchemyReviewOutputUnitOfWork, session_factory),
            queue,
            worker_id=claimed.worker_id,
            expected_attempt=claimed.attempt,
            run_url=run_url,
            now=now,
            parser=SubprocessSourceParser(),
        )

        async def execute(
            vcs: VcsProvider,
            source: AttemptRepositorySource | None,
            stage: ReviewContextStage | None,
        ) -> bool:
            reflection_pass: ReflectionPass | None = None
            change_summary: ChangeSummaryModel | None = None
            if provider_factory is not None:
                provider = provider_factory(claimed)
            else:
                assert source is not None
                model_provider = attempt_model_provider(gateway, source, claimed)
                provider = model_provider
                reflection_pass = model_provider.reflection_pass
                change_summary = model_provider.change_summary
            return await process_review_run(
                claimed.run_id,
                CheckpointedProvider(provider, checkpoint),
                session_factory,
                vcs,
                output=output,
                trace=trace,
                context_stage=stage,
                reflection_pass=reflection_pass,
                vcs_provider_selector=BoundVcsProviderSelector(expected.locator, vcs),
                change_summary=change_summary,
            )

        if expected.provider == "gitlab":
            if gitlab is None or claimed.engine != "fast":
                raise RunFailure("diff_fetch_failed", "GitLab review capability is unavailable")
            async with gitlab.attempt(
                claimed=claimed, expected_input=expected, checkpoint=checkpoint, trace=trace
            ) as bundle:
                return await execute(bundle.vcs, bundle.source, bundle.context_stage)
        if expected.provider == "bitbucket":
            if claimed.engine != "fast":
                raise RunFailure(
                    "bitbucket_engine_unsupported", "Bitbucket supports only the fast review engine"
                )
            if bitbucket is None:
                raise RunFailure(
                    "bitbucket_fetch_failed", "Bitbucket review capability is unavailable"
                )
            async with bitbucket.attempt(
                claimed=claimed, expected_input=expected, checkpoint=checkpoint, trace=trace
            ) as bb_bundle:
                return await execute(bb_bundle.vcs, bb_bundle.source, bb_bundle.context_stage)
        if expected.provider != "github":
            raise RunFailure("diff_fetch_failed", "Review provider is unavailable")
        if github is None:
            raise RunFailure("github_forbidden", "the GitHub App is not configured")
        return await execute(
            github.vcs,
            github.run_source(claimed.run_id) if provider_factory is None else None,
            github.context_stage(trace, checkpoint) if github.context_stage else None,
        )

    enqueue = TryEnqueueWebhookRun(
        eligibility=github.eligibility if github is not None else _EligibilityUnavailable(),
        uow_factory=partial(SqlAlchemyWebhookRunUnitOfWork, session_factory),
        publisher=queue,
        cancellation_signals=PublishCancellationSignals(
            uow_factory=partial(SqlAlchemyPullRequestProjectionUnitOfWork, session_factory),
            publisher=queue,
        ),
    )
    handle_run = HandleReviewRun(
        uow_factory=lifecycle,
        pipeline=pipeline,
        retry_queue=queue,
        check_runs=github.check_runs if github is not None else None,
        provider_notifiers=_provider_notifiers(lifecycle, gitlab, bitbucket),
        worker_id=settings.worker_id,
        selection=SqlAlchemyBranchSelectionRule(session_factory),
        delays=delays,
        attempt_deadline=attempt_deadline,
        heartbeat_interval=heartbeat_interval,
        run_url=run_url,
        now=now,
    )
    return WorkerProcess(
        handle_run=handle_run,
        handle_delivery=HandleRunDelivery(
            SqlAlchemyRunDeliveryReader(session_factory), handle_run.execute
        ),
        publish_review=PublishRunReview(
            uow_factory=lifecycle,
            reviews=github.reviews if github is not None else None,
            gitlab_reviews=gitlab_reviews,
            gitlab_publications=gitlab.publications if gitlab is not None else None,
            bitbucket_publications=bitbucket.publications if bitbucket is not None else None,
            bitbucket_statuses=bitbucket.statuses if bitbucket is not None else None,
            check_runs=github.check_runs if github is not None else None,
            trace=trace,
            pr_badges=pr_badges,
            run_url=run_url,
            now=now,
        ),
        enqueue=enqueue,
        sweep=(
            SweepNoCi(
                uow_factory=lambda: SqlAlchemySweepNoCiUnitOfWork(session_factory),
                enqueuer=enqueue,
            )
            if github is not None
            else None
        ),
        leader_tasks=leader_tasks,
        bitbucket_status_reconciler=(
            bitbucket.status_reconciler if bitbucket is not None else None
        ),
    )


def _order_leader_tasks(tasks: Iterable[ScheduledTask]) -> list[ScheduledTask]:
    """Place `reconcile` last so it consumes only remaining tick headroom (#556)."""
    items = list(tasks)
    reconcile = [t for t in items if t.name == "reconcile"]
    others = [t for t in items if t.name != "reconcile"]
    return others + reconcile


async def run_worker(
    settings: WorkerSettings,
    *,
    stop: asyncio.Event | None = None,
    provider_factory: ProviderFactory | None = None,
    delays: RetryDelays | None = None,
    leader_period: float = 30.0,
    github_transport: httpx.AsyncBaseTransport | None = None,
    llm_transport: httpx.AsyncBaseTransport | None = None,
    fx_transport: httpx.AsyncBaseTransport | None = None,
    gitlab_transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
    bitbucket_transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
) -> None:
    """Consume until cancelled or stopped; main owns the process signal deadline."""
    async with stop_during_startup(stop) as startup_complete:
        await _run_worker(
            settings,
            stop=stop,
            startup_complete=startup_complete,
            provider_factory=provider_factory,
            delays=delays,
            leader_period=leader_period,
            github_transport=github_transport,
            llm_transport=llm_transport,
            fx_transport=fx_transport,
            gitlab_transport_factory=gitlab_transport_factory,
            bitbucket_transport_factory=bitbucket_transport_factory,
        )


async def _build_llm_gateways(
    settings: WorkerSettings,
    stack: AsyncExitStack,
    session_factory: async_sessionmaker[AsyncSession],
    llm_transport: httpx.AsyncBaseTransport | None,
    fx_transport: httpx.AsyncBaseTransport | None,
) -> tuple[LlmGateway | None, LlmGateway | None]:
    """The gateway of runs and the one of rules simulations; ``None`` without ``LLM_*``."""
    if settings.llm is None:
        _LOGGER.warning("LLM_MODEL is not set: %s; every review run fails", LLM_NOT_CONFIGURED)
        return None, None
    # One gateway of each kind and separate LLM/ECB HTTP pools per process.
    result_cache: RedisReviewResultCache | None = None
    fx_store: RedisFxQuoteStore | None = None
    if settings.redis_url is not None:
        # Second client on the same URL. Tokens, AST, and trees keep the shared client of
        # ``_run_worker``, whose socket wait is unchanged (#209, #315).
        result_redis = Redis.from_url(
            settings.redis_url,
            socket_connect_timeout=REVIEW_RESULT_CACHE_SOCKET_TIMEOUT_SECONDS,
            socket_timeout=REVIEW_RESULT_CACHE_SOCKET_TIMEOUT_SECONDS,
        )
        stack.push_async_callback(result_redis.aclose)
        result_cache = RedisReviewResultCache(cast(RedisLike, result_redis))
        fx_store = RedisFxQuoteStore(cast(RedisLike, result_redis))
    llm_client = await stack.enter_async_context(httpx.AsyncClient(transport=llm_transport))
    fx_client = await stack.enter_async_context(httpx.AsyncClient(transport=fx_transport))
    fx_provider = EcbFxQuoteCache(EcbFxRateAdapter(fx_client), store=fx_store)
    gateway = build_gateway(
        settings.llm,
        llm_client,
        session_factory,
        fx_provider=fx_provider,
        result_cache=result_cache,
    )
    return gateway, build_simulation_gateway(
        settings.llm, llm_client, session_factory, fx_provider=fx_provider
    )


if TYPE_CHECKING:
    from aio_pika.abc import AbstractQueue

    from app.bootstrap.code_index_worker import IndexConsumer
    from app.modules.reviews.application.execute_rules_simulation import ExecuteRulesSimulation


@dataclass(frozen=True)
class _WorkerTransports:
    provider_factory: ProviderFactory | None
    delays: RetryDelays | None
    leader_period: float
    github_transport: httpx.AsyncBaseTransport | None
    llm_transport: httpx.AsyncBaseTransport | None
    fx_transport: httpx.AsyncBaseTransport | None
    gitlab_transport_factory: Callable[[], httpx.AsyncBaseTransport] | None
    bitbucket_transport_factory: Callable[[], httpx.AsyncBaseTransport] | None


@dataclass(frozen=True)
class _WorkerRuntime:
    settings: WorkerSettings
    engine: AsyncEngine
    channels: AmqpChannels
    process: WorkerProcess
    index: IndexConsumer | None
    execute_simulation: ExecuteRulesSimulation
    stop: asyncio.Event | None
    leader_period: float
    run_queue: AbstractQueue
    publish_queue: AbstractQueue
    simulation_queue: AbstractQueue


def _worker_leader_tasks(
    settings: WorkerSettings,
    session_factory: async_sessionmaker[AsyncSession],
    index: IndexConsumer | None,
) -> LeaderTasks:
    # Order inside the shared 10s tick budget (#556): converge, dispatch, GC, TTL and
    # hourly `run_data_retention` run first; `reconcile` runs last on remaining headroom.
    return LeaderTasks(
        _order_leader_tasks(
            [
                *index_leader_tasks(settings.code_index, session_factory, index),
                run_data_retention_scheduled_task(settings.run_data_retention, session_factory),
            ]
        )
    )


def _compose_runtime_process(
    settings: WorkerSettings,
    session_factory: async_sessionmaker[AsyncSession],
    channels: AmqpChannels,
    *,
    client: httpx.AsyncClient | None,
    redis: Redis | None,
    gateway: LlmGateway | None,
    index: IndexConsumer | None,
    transports: _WorkerTransports,
) -> WorkerProcess:
    gitlab = (
        build_gitlab_review_worker_resources(
            settings=settings.gitlab,
            session_factory=session_factory,
            redis=cast(RedisLike | None, redis),
            execution_profile=execution_profile_of(settings.llm),
            transport_factory=transports.gitlab_transport_factory,
        )
        if settings.gitlab is not None
        else None
    )
    bitbucket = (
        BitbucketReviewWorkerResources(
            session_factory=session_factory,
            cipher=settings.bitbucket_cipher,
            redis=cast(RedisLike | None, redis),
            execution_profile=execution_profile_of(settings.llm),
            transport_factory=transports.bitbucket_transport_factory,
        )
        if settings.bitbucket_cipher is not None
        else None
    )
    return compose_worker_process(
        settings=settings,
        session_factory=session_factory,
        queue=channels.publisher,
        github=github_adapters(settings, client, session_factory, cast(RedisLike | None, redis)),
        gitlab=gitlab,
        bitbucket=bitbucket,
        gateway=gateway,
        provider_factory=transports.provider_factory,
        delays=transports.delays,
        leader_tasks=_worker_leader_tasks(settings, session_factory, index),
    )


def _spawn_worker_consumers(
    tasks: asyncio.TaskGroup, runtime: _WorkerRuntime, stop_options: dict[str, asyncio.Event]
) -> list[asyncio.Task[None]]:
    consumers = [
        tasks.create_task(
            consume(
                runtime.run_queue,
                partial(
                    handle_run_delivery,
                    handler=runtime.process.handle_delivery.execute,
                    publisher=runtime.channels.publisher,
                ),
                **stop_options,
            )
        ),
        tasks.create_task(
            consume(
                runtime.publish_queue,
                partial(
                    handle_publish_delivery,
                    handler=runtime.process.publish_review.execute,
                    publisher=runtime.channels.publisher,
                ),
                **stop_options,
            )
        ),
        tasks.create_task(
            consume(
                runtime.simulation_queue,
                partial(
                    handle_simulation_delivery,
                    handler=runtime.execute_simulation.execute,
                    publisher=runtime.channels.publisher,
                ),
                **stop_options,
            )
        ),
    ]
    if runtime.index is not None:
        consumers.append(tasks.create_task(runtime.index.consume(**stop_options)))
    return consumers


def _spawn_worker_background(
    tasks: asyncio.TaskGroup, runtime: _WorkerRuntime
) -> list[asyncio.Task[None]]:
    background = [
        tasks.create_task(
            run_background(
                runtime.stop,
                partial(
                    run_as_leader,
                    runtime.engine,
                    WORKER_LEADER_LOCK,
                    runtime.leader_period,
                    runtime.process.leader_tick,
                    name="worker",
                ),
            )
        )
    ]
    # Beats only once the consumers are attached; any failed task ends the group.
    if runtime.settings.heartbeat_file is not None:
        background.append(
            tasks.create_task(
                run_background(runtime.stop, partial(beat, runtime.settings.heartbeat_file))
            )
        )
    return background


async def _serve_worker(runtime: _WorkerRuntime) -> None:
    stop_options = {} if runtime.stop is None else {"stop": runtime.stop}
    try:
        async with asyncio.TaskGroup() as tasks:
            consumers = _spawn_worker_consumers(tasks, runtime, stop_options)
            background = _spawn_worker_background(tasks, runtime)
            if runtime.stop is not None:
                tasks.create_task(supervise_shutdown(runtime.stop, consumers, background))
    finally:
        # Join every owned phase before resource contexts close, including TaskGroup exits.
        await finish_cleanup(
            runtime.process.handle_run.wait_for_quiescence(), prior_error=sys.exception()
        )


async def _open_github_client(
    settings: WorkerSettings,
    stack: AsyncExitStack,
    github_transport: httpx.AsyncBaseTransport | None,
) -> httpx.AsyncClient | None:
    if not settings.github_app_configured:
        return None
    return await stack.enter_async_context(
        httpx.AsyncClient(
            base_url=settings.github_api_url, timeout=10.0, transport=github_transport
        )
    )


def _open_redis_client(settings: WorkerSettings, stack: AsyncExitStack) -> Redis | None:
    if settings.redis_url is None:
        return None
    # Tokens, AST facts, and file trees. Pool connects on first use; failure reads as a miss.
    redis = Redis.from_url(settings.redis_url)
    stack.push_async_callback(redis.aclose)
    return redis


async def _open_worker_runtime(
    settings: WorkerSettings,
    engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    channels: AmqpChannels,
    *,
    process: WorkerProcess,
    index: IndexConsumer | None,
    simulation_gateway: LlmGateway | None,
    stop: asyncio.Event | None,
    leader_period: float,
) -> _WorkerRuntime:
    # A channel of its own: a simulation and a review do not wait for each other.
    execute_simulation = build_execute_rules_simulation(
        simulation_gateway,
        session_factory,
        execution_profile=execution_profile_of(settings.llm),
    )
    return _WorkerRuntime(
        settings=settings,
        engine=engine,
        channels=channels,
        process=process,
        index=index,
        execute_simulation=execute_simulation,
        stop=stop,
        leader_period=leader_period,
        run_queue=await channels.consumer_queue(run_queue_name("fast")),
        publish_queue=await channels.consumer_queue(PUBLISH_QUEUE),
        simulation_queue=await channels.consumer_queue(SIMULATION_QUEUE),
    )


async def _run_in_stack(
    settings: WorkerSettings,
    stack: AsyncExitStack,
    transports: _WorkerTransports,
    *,
    stop: asyncio.Event | None,
    startup_complete: asyncio.Event,
) -> None:
    # SD §13: a SQL error in a log carries no bound parameters (paths, symbol names).
    engine = create_async_engine(settings.database_url, pool_pre_ping=True, hide_parameters=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    stack.push_async_callback(engine.dispose)
    client = await _open_github_client(settings, stack, transports.github_transport)
    gateway, sim_gw = await _build_llm_gateways(
        settings, stack, session_factory, transports.llm_transport, transports.fx_transport
    )
    redis = _open_redis_client(settings, stack)
    eff_delays = transports.delays or RetryDelays()
    async with amqp_channels(settings.rabbitmq_url, eff_delays) as channels:
        # The index.repo consumer (#142); None without a GitHub App or Bitbucket keyring.
        index = await stack.enter_async_context(
            index_consumer(
                settings,
                channels.connection,
                session_factory,
                eff_delays,
                transports.github_transport,
            )
        )
        process = _compose_runtime_process(
            settings,
            session_factory,
            channels,
            client=client,
            redis=redis,
            gateway=gateway,
            index=index,
            transports=transports,
        )
        await _consume_with_runtime(
            settings,
            engine,
            session_factory,
            channels,
            process=process,
            index=index,
            sim_gw=sim_gw,
            stop=stop,
            startup_complete=startup_complete,
            leader_period=transports.leader_period,
        )


async def _consume_with_runtime(
    settings: WorkerSettings,
    engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    channels: AmqpChannels,
    *,
    process: WorkerProcess,
    index: IndexConsumer | None,
    sim_gw: LlmGateway | None,
    stop: asyncio.Event | None,
    startup_complete: asyncio.Event,
    leader_period: float,
) -> None:
    runtime = await _open_worker_runtime(
        settings,
        engine,
        session_factory,
        channels,
        process=process,
        index=index,
        simulation_gateway=sim_gw,
        stop=stop,
        leader_period=leader_period,
    )
    _LOGGER.info("Review worker %s is consuming", settings.worker_id)
    startup_complete.set()
    if stop is not None and stop.is_set():
        return
    await _serve_worker(runtime)


async def _run_worker(
    settings: WorkerSettings,
    *,
    stop: asyncio.Event | None,
    startup_complete: asyncio.Event,
    provider_factory: ProviderFactory | None = None,
    delays: RetryDelays | None = None,
    leader_period: float = 30.0,
    github_transport: httpx.AsyncBaseTransport | None = None,
    llm_transport: httpx.AsyncBaseTransport | None = None,
    fx_transport: httpx.AsyncBaseTransport | None = None,
    gitlab_transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
    bitbucket_transport_factory: Callable[[], httpx.AsyncBaseTransport] | None = None,
) -> None:
    """Consume until cancelled; the caller owns signal handling.

    The transports replace the network in tests of this very composition.
    """
    if stop is not None and stop.is_set():
        return
    if settings.heartbeat_file is not None:
        reset(settings.heartbeat_file)
    transports = _WorkerTransports(
        provider_factory=provider_factory,
        delays=delays,
        leader_period=leader_period,
        github_transport=github_transport,
        llm_transport=llm_transport,
        fx_transport=fx_transport,
        gitlab_transport_factory=gitlab_transport_factory,
        bitbucket_transport_factory=bitbucket_transport_factory,
    )
    async with AsyncExitStack() as stack:
        await _run_in_stack(
            settings, stack, transports, stop=stop, startup_complete=startup_complete
        )


def main() -> None:
    configure_logging("worker")
    tracing = configure_tracing("worker")
    try:
        run_with_signals(
            lambda stop: run_worker(WorkerSettings.from_environment(os.environ), stop=stop)
        )
    finally:
        shutdown_tracing(tracing)


if __name__ == "__main__":
    main()
