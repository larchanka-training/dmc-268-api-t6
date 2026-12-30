"""Durable provider-bound receipts and a shared retryable projection engine."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Protocol, cast
from uuid import UUID, uuid4

from app.common.application.log_token import log_token
from app.common.application.unit_of_work import UnitOfWork
from app.modules.integrations.webhooks.application.github_installation_dispatch import (
    InstallationDeliveryDispatchResult,
    InstallationDeliveryDispatchStatus,
)

_LEASE = timedelta(minutes=5)
_DISPATCH_TIMEOUT_SECONDS = 240.0
_FAILURE_RETRY = timedelta(seconds=30)
_RUN_TRIGGER_RETRY = timedelta(seconds=30)
_PUSH_CONTINUATION_RETRY = timedelta(0)
_PUSH_CANDIDATE_RETRY = timedelta(seconds=30)
_PUSH_PROVIDER_MAX_WAIT = timedelta(hours=6)
_RUN_TRIGGER_MAX_WAIT = timedelta(hours=1)
_UNKNOWN_INSTALLATION_RETRY = timedelta(minutes=5)
_MAX_DISPATCH_ATTEMPTS = 3
# Finished receipts (projected, failed, or deferred and not revived since) are kept this long.
RECEIPT_RETENTION = timedelta(days=30)
_LOGGER = logging.getLogger(__name__)
_DEFERRED = frozenset(
    {
        InstallationDeliveryDispatchStatus.IGNORED_UNKNOWN_INSTALLATION,
        InstallationDeliveryDispatchStatus.IGNORED_UNKNOWN_REPOSITORY,
        InstallationDeliveryDispatchStatus.DEFERRED_KNOWN_EVENT,
        InstallationDeliveryDispatchStatus.DEFERRED_REPOSITORY_DETAILS,
    }
)


class WebhookDispatchRetry(Exception):
    """A provider retry window that must not consume receipt failure attempts."""

    def __init__(self, delay_seconds: int) -> None:
        self.delay_seconds = max(delay_seconds, 30)
        super().__init__("provider_retry")


class FailureCategory(StrEnum):
    """Coarse, message-free reason a delivery failed (docs/WEBHOOK_WORKER.md, failure log)."""

    TIMEOUT = "timeout"
    GITHUB_REQUEST = "github_request"
    GITLAB_REQUEST = "gitlab_request"
    DATABASE = "database"
    INTERNAL = "internal"


class FailureStage(StrEnum):
    """Where processing a delivery failed (docs/WEBHOOK_WORKER.md, failure log)."""

    CLAIM = "claim"
    DISPATCH = "dispatch"
    FINALIZE = "finalize"


@dataclass(frozen=True)
class WebhookReceipt:
    """Opaque JSON receipt; only transport and storage adapters decode it."""

    delivery_id: str
    event_name: str
    payload_json: str = field(repr=False)
    provider: str = "github"
    origin_provider_installation_id: UUID | None = None
    origin_repository_id: UUID | None = None
    origin_binding_generation: int | None = None
    origin_webhook_generation: int | None = None
    # Set on a claimed receipt, from the row, so that every attempt carries the same time. Not
    # part of what the delivery is: a claimed receipt equals the one that was stored.
    received_at: datetime | None = field(default=None, compare=False)

    def __post_init__(self) -> None:
        if self.provider not in {"github", "gitlab", "bitbucket"}:
            raise ValueError("unsupported webhook provider")
        if self.provider == "gitlab" and not isinstance(self.origin_provider_installation_id, UUID):
            raise ValueError("GitLab receipt requires an immutable origin UUID")
        if self.provider == "bitbucket" and (
            not isinstance(self.origin_provider_installation_id, UUID)
            or not isinstance(self.origin_repository_id, UUID)
            or type(self.origin_binding_generation) is not int
            or type(self.origin_webhook_generation) is not int
            or self.origin_binding_generation <= 0
            or self.origin_webhook_generation <= 0
        ):
            raise ValueError("Bitbucket receipt requires a repository origin and generations")


@dataclass(frozen=True)
class ReplayBatchResult:
    """Selection fullness and completed handling; a full scan is not proof of progress."""

    scanned_count: int
    handled_count: int
    error_count: int
    limit: int

    @property
    def full(self) -> bool:
        return self.scanned_count == self.limit


class GitHubWebhookReceiptStore(Protocol):
    """Flush-only operations for the durable receipt and projection claim."""

    async def save(self, delivery: WebhookReceipt) -> bool: ...

    async def claim(
        self, delivery_id: str, token: UUID, now: datetime, until: datetime
    ) -> WebhookReceipt | None: ...

    async def mark_projected(self, delivery_id: str, token: UUID, at: datetime) -> None: ...

    async def fail_push_candidates(self, delivery_id: str, token: UUID, at: datetime) -> None: ...

    async def retry_push_continuation(
        self, delivery_id: str, token: UUID, retry_after: datetime
    ) -> None: ...

    async def retry_run_trigger(
        self,
        delivery_id: str,
        token: UUID,
        retry_after: datetime,
        *,
        now: datetime,
        received_before: datetime,
    ) -> bool:
        """Reset consecutive failures and release or expire a wait; lost claim raises.

        Return True when the original receipt timestamp is at/before the age cutoff.
        """
        ...

    async def release(
        self,
        delivery_id: str,
        token: UUID,
        retry_after: datetime,
        deferred_at: datetime,
        max_attempts: int,
    ) -> bool:
        """Retry a deferred delivery later; the last attempt sets projection_deferred_at (True).

        The receipt is then not selected until it is revived: by ``wake_receipts`` or, for
        installation events, by the hourly ``ReviveDeferredInstallationDeliveries``.
        """
        ...

    async def purge_finished(self, before: datetime) -> int: ...

    async def release_after_dispatch_failure(
        self,
        delivery_id: str,
        token: UUID,
        retry_after: datetime,
        failed_at: datetime,
        max_attempts: int,
    ) -> bool:
        """Retry a failed delivery later; the last attempt sets projection_failed_at (True).

        A failed receipt is never selected again.
        """
        ...

    async def pending_ids(self, now: datetime, limit: int) -> tuple[str, ...]: ...


class PushProviderRetryReceiptStore(Protocol):
    """Bitbucket provider retry disposition for receipts awaiting a push page."""

    async def retry_push_provider(
        self,
        delivery_id: str,
        token: UUID,
        retry_after: datetime,
        *,
        now: datetime,
        received_before: datetime,
    ) -> bool: ...


class GitHubWebhookReceiptUnitOfWork(UnitOfWork, Protocol):
    @property
    def receipts(self) -> GitHubWebhookReceiptStore: ...


class GitHubDeliveryDispatcher(Protocol):
    async def execute(self, delivery: WebhookReceipt) -> InstallationDeliveryDispatchResult: ...


class ReceiveWebhookDelivery:
    """Commit each receipt and expose a replay sweep for a separate worker.

    Claim leases prevent concurrent projection. A process crash leaves the JSONB
    receipt reclaimable after the lease expires. Downstream projectors must be
    idempotent because a crash after their side effect can still cause replay.
    """

    def __init__(
        self,
        *,
        provider: str,
        uow_factory: Callable[[], GitHubWebhookReceiptUnitOfWork],
        dispatcher: GitHubDeliveryDispatcher | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        dispatch_timeout_seconds: float = _DISPATCH_TIMEOUT_SECONDS,
        action_of: Callable[[WebhookReceipt], str | None] | None = None,
        classify_failure: Callable[[BaseException], FailureCategory] | None = None,
    ) -> None:
        if provider not in {"github", "gitlab", "bitbucket"}:
            raise ValueError("unsupported webhook provider")
        self._provider = provider
        self._provider_label = {"github": "GitHub", "gitlab": "GitLab", "bitbucket": "Bitbucket"}[
            provider
        ]
        if not 0 < dispatch_timeout_seconds < _LEASE.total_seconds():
            raise ValueError("dispatch timeout must be shorter than claim lease")
        self._uow_factory = uow_factory
        self._dispatcher = dispatcher
        self._now = now
        self._dispatch_timeout_seconds = dispatch_timeout_seconds
        # Reads the action out of the opaque receipt for the failure line; the transport
        # adapter supplies it, since only that layer decodes the payload.
        self._action_of = action_of
        # Names the library family of a failure for the same line; the composition root
        # supplies it, since only infrastructure knows the HTTP and database libraries.
        self._classify_failure = classify_failure

    async def execute(self, delivery: WebhookReceipt) -> InstallationDeliveryDispatchStatus:
        if delivery.provider != self._provider:
            raise ValueError("webhook receipt provider does not match receiver")
        async with self._uow_factory() as uow:
            inserted = await uow.receipts.save(delivery)
            await uow.commit()
        status = (
            InstallationDeliveryDispatchStatus.PENDING
            if inserted
            else InstallationDeliveryDispatchStatus.DUPLICATE
        )
        _LOGGER.info(
            "%s webhook receipt %s status=%s",
            self._provider_label,
            delivery.delivery_id,
            status.value,
        )
        return status

    async def replay_pending(self, *, limit: int = 100) -> int:
        """Compatibility projection of completed handling, including deferrals."""
        return (await self.replay_batch(limit=limit)).handled_count

    async def replay_batch(self, *, limit: int = 100) -> ReplayBatchResult:
        """Project one bounded selection; report scans separately from handling and errors."""
        if self._dispatcher is None:
            raise RuntimeError("webhook dispatcher is not configured")
        if limit < 1:
            raise ValueError("limit must be positive")
        async with self._uow_factory() as uow:
            delivery_ids = await uow.receipts.pending_ids(self._now(), limit)
        scanned = len(delivery_ids)
        projected = deferred = final = errors = 0
        for delivery_id in delivery_ids:
            try:
                outcome = await self._project(delivery_id)
            except Exception as exc:
                errors += 1
                _LOGGER.error(
                    "%s webhook projection failed for delivery %s",
                    self._provider_label,
                    delivery_id,
                    extra={"error_type": type(exc).__name__, "provider": self._provider},
                )
                continue
            if outcome is not None:
                status, last_attempt = outcome
                projected += 1
                deferred += (
                    status in _DEFERRED
                    or status == InstallationDeliveryDispatchStatus.DEFERRED_RUN_TRIGGER
                    or status == InstallationDeliveryDispatchStatus.CONTINUING_PUSH
                    or status == InstallationDeliveryDispatchStatus.WAITING_PUSH_CANDIDATE
                    or status == InstallationDeliveryDispatchStatus.WAITING_PUSH_PROVIDER
                )
                final += last_attempt
        if delivery_ids:
            _LOGGER.info(
                "%s webhook sweep: %d handled, %d deferred, %d deferred for good",
                self._provider_label,
                projected,
                deferred,
                final,
            )
        return ReplayBatchResult(scanned, projected, errors, limit)

    async def purge_finished(self, retention: timedelta = RECEIPT_RETENTION) -> int:
        """Delete finished receipts older than ``retention`` (docs/WEBHOOK_WORKER.md)."""
        async with self._uow_factory() as uow:
            purged = await uow.receipts.purge_finished(self._now() - retention)
            await uow.commit()
        if purged:
            _LOGGER.info("Purged %d finished %s webhook receipts", purged, self._provider_label)
        return purged

    async def _project(
        self, delivery_id: str
    ) -> tuple[InstallationDeliveryDispatchStatus, bool] | None:
        """Dispatch one claimed receipt; the flag marks an ordinary final deferral."""
        dispatcher = self._dispatcher
        if dispatcher is None:
            raise RuntimeError("webhook dispatcher is not configured")
        token = uuid4()
        now = self._now()
        try:
            async with self._uow_factory() as uow:
                delivery = await uow.receipts.claim(delivery_id, token, now, now + _LEASE)
                if delivery is not None and delivery.provider != self._provider:
                    raise ValueError("webhook receipt provider does not match receiver")
                # A provider store may terminalize an inactive origin without dispatch.
                # Commit that flush-only disposition even when claim returns None.
                await uow.commit()
                if delivery is None:
                    return None
        except Exception as exc:
            self._log_failure(delivery_id, None, FailureStage.CLAIM, exc)
            raise

        try:
            result = await asyncio.wait_for(
                dispatcher.execute(delivery), timeout=self._dispatch_timeout_seconds
            )
        except WebhookDispatchRetry as retry:
            now = self._now()
            retry_at = now + timedelta(seconds=retry.delay_seconds)
            async with self._uow_factory() as uow:
                expired = await cast(
                    "PushProviderRetryReceiptStore", uow.receipts
                ).retry_push_provider(
                    delivery_id,
                    token,
                    retry_at,
                    now=now,
                    received_before=now - _PUSH_PROVIDER_MAX_WAIT,
                )
                await uow.commit()
            if expired:
                _LOGGER.warning(
                    "%s webhook delivery %s failed reason=provider_retry_expired",
                    self._provider_label,
                    delivery_id,
                )
                return InstallationDeliveryDispatchStatus.FAILED_PUSH_PROVIDER, False
            _LOGGER.info(
                "%s webhook delivery %s waiting %d seconds for provider retry",
                self._provider_label,
                delivery_id,
                retry.delay_seconds,
            )
            return InstallationDeliveryDispatchStatus.WAITING_PUSH_PROVIDER, False
        except Exception as exc:
            # Logged before the release so the line exists even if the release fails too.
            self._log_failure(delivery_id, delivery, FailureStage.DISPATCH, exc)
            async with self._uow_factory() as uow:
                failed_at = self._now()
                failed = await uow.receipts.release_after_dispatch_failure(
                    delivery_id,
                    token,
                    failed_at + _FAILURE_RETRY,
                    failed_at,
                    _MAX_DISPATCH_ATTEMPTS,
                )
                await uow.commit()
            if failed:
                # Logged after the commit: a failed commit leaves the receipt retryable.
                _LOGGER.warning(
                    "%s webhook delivery %s failed after its last attempt: %s",
                    self._provider_label,
                    delivery_id,
                    type(exc).__name__,
                )
            raise

        retry_note = ""
        final = False
        wait_expired = False
        try:
            async with self._uow_factory() as uow:
                if result.status == InstallationDeliveryDispatchStatus.FAILED_PUSH_CANDIDATES:
                    await uow.receipts.fail_push_candidates(delivery_id, token, self._now())
                elif result.status == InstallationDeliveryDispatchStatus.DEFERRED_RUN_TRIGGER:
                    now = self._now()
                    retry_at = now + _RUN_TRIGGER_RETRY
                    wait_expired = await uow.receipts.retry_run_trigger(
                        delivery_id,
                        token,
                        retry_at,
                        now=now,
                        received_before=now - _RUN_TRIGGER_MAX_WAIT,
                    )
                    retry_note = f" retry_at={'none' if wait_expired else retry_at.isoformat()}"
                elif result.status in (
                    InstallationDeliveryDispatchStatus.CONTINUING_PUSH,
                    InstallationDeliveryDispatchStatus.WAITING_PUSH_CANDIDATE,
                ):
                    now = self._now()
                    waiting = (
                        result.status == InstallationDeliveryDispatchStatus.WAITING_PUSH_CANDIDATE
                    )
                    retry_at = now + (
                        _PUSH_CANDIDATE_RETRY if waiting else _PUSH_CONTINUATION_RETRY
                    )
                    await uow.receipts.retry_push_continuation(delivery_id, token, retry_at)
                    retry_note = f" retry_at={retry_at.isoformat()}"
                elif result.status in _DEFERRED:
                    now = self._now()
                    retry_at = now + _UNKNOWN_INSTALLATION_RETRY
                    final = await uow.receipts.release(
                        delivery_id, token, retry_at, now, _MAX_DISPATCH_ATTEMPTS
                    )
                    retry_note = f" retry_at={'none' if final else retry_at.isoformat()}"
                else:
                    await uow.receipts.mark_projected(delivery_id, token, self._now())
                await uow.commit()
        except Exception as exc:
            self._log_failure(delivery_id, delivery, FailureStage.FINALIZE, exc, result)
            raise
        if result.status == InstallationDeliveryDispatchStatus.FAILED_PUSH_CANDIDATES:
            _LOGGER.warning(
                "%s webhook delivery %s terminal reason=candidate_exhausted",
                self._provider_label,
                delivery_id,
            )
        elif result.detail == "binding_generation_changed":
            _LOGGER.warning(
                "%s webhook delivery %s terminal reason=binding_generation_changed",
                self._provider_label,
                delivery_id,
            )
        if wait_expired:
            _LOGGER.warning(
                "%s webhook delivery %s failed after supersession wait reached its age limit",
                self._provider_label,
                delivery_id,
            )
        elif final:
            # Logged after the commit: a failed commit leaves the receipt retryable.
            # Linking the installation wakes it up again (wake_receipts); installation
            # events of linked installations received within the revival window are
            # also revived hourly (ReviveDeferredInstallationDeliveries).
            _LOGGER.warning(
                "%s webhook delivery %s deferred after its last attempt: %s",
                self._provider_label,
                delivery_id,
                result.status.value,
            )
        # One line per delivery: why a label (or any event) did or did not become a Run.
        # Ids, statuses and reasons only; never the payload or a credential.
        _LOGGER.info(
            "%s webhook delivery %s event=%s status=%s detail=%s%s",
            self._provider_label,
            delivery_id,
            log_token(delivery.event_name) or "-",
            result.status.value,
            result.detail or "-",
            retry_note,
        )
        return result.status, final

    def _log_failure(
        self,
        delivery_id: str,
        delivery: WebhookReceipt | None,
        stage: FailureStage,
        exc: Exception,
        result: InstallationDeliveryDispatchResult | None = None,
    ) -> None:
        """One message-free failure line; the sweep never renders the exception traceback.

        Class names and plain tokens only: an exception message can carry a URL or an
        identifier, so it is never logged here. ``result`` is the dispatch outcome a failed
        finalize leaves behind (a Run may already exist). A field that cannot be computed
        falls back to a default after a diagnostic record, so the line is always written.
        """
        event = (log_token(delivery.event_name) if delivery is not None else None) or "-"
        action = "-"
        reader = self._action_of
        if delivery is not None and reader is not None:
            action = _failure_field(
                self._provider_label, delivery_id, "action", "-", lambda: reader(delivery) or "-"
            )
        classify = self._classify_failure
        category: str = FailureCategory.INTERNAL
        if isinstance(exc, TimeoutError):  # the dispatch timeout needs no library knowledge
            category = FailureCategory.TIMEOUT
        elif classify is not None:
            category = _failure_field(
                self._provider_label,
                delivery_id,
                "category",
                FailureCategory.INTERNAL,
                lambda: classify(exc),
            )
        outcome = ""
        if result is not None:
            rendered = _failure_field(
                self._provider_label,
                delivery_id,
                "outcome",
                "-",
                lambda: f"{result.status.value} detail={result.detail or '-'}",
            )
            outcome = f" outcome={rendered}"
        # Not guarded: JsonFormatter turns its own failure into a safe line (telemetry.py), and
        # logging reports an emit error itself (Handler.handleError, stderr).
        _LOGGER.warning(
            "%s webhook delivery %s event=%s action=%s failed stage=%s category=%s error=%s%s",
            self._provider_label,
            delivery_id,
            event,
            action,
            stage,
            category,
            type(exc).__name__,
            outcome,
        )


class ReceiveGitHubDelivery(ReceiveWebhookDelivery):
    """Compatibility entrypoint with fixed GitHub provider semantics."""

    def __init__(
        self,
        *,
        uow_factory: Callable[[], GitHubWebhookReceiptUnitOfWork],
        dispatcher: GitHubDeliveryDispatcher | None = None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        dispatch_timeout_seconds: float = _DISPATCH_TIMEOUT_SECONDS,
        action_of: Callable[[WebhookReceipt], str | None] | None = None,
        classify_failure: Callable[[BaseException], FailureCategory] | None = None,
    ) -> None:
        super().__init__(
            provider="github",
            uow_factory=uow_factory,
            dispatcher=dispatcher,
            now=now,
            dispatch_timeout_seconds=dispatch_timeout_seconds,
            action_of=action_of,
            classify_failure=classify_failure,
        )


def _failure_field(
    provider_label: str, delivery_id: str, field: str, default: str, compute: Callable[[], str]
) -> str:
    """``compute()``, or ``default`` after a WARNING that names the field and the error class.

    The error message is never logged: the action reader parses the payload, so a message
    could carry a fragment of it.
    """
    try:
        return compute()
    except Exception as error:
        _LOGGER.warning(
            "%s webhook delivery %s failure line: %s fell back to %s after %s",
            provider_label,
            delivery_id,
            field,
            default,
            type(error).__name__,
        )
        return default
