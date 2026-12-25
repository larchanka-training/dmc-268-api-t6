"""Checks for webhook delivery_id chain logging from receipt to projection (#468 Part 3)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from uuid import uuid4

import pytest

from app.modules.integrations.webhooks.application.github_installation_dispatch import (
    InstallationDeliveryDispatchResult,
    InstallationDeliveryDispatchStatus,
)
from app.modules.integrations.webhooks.application.receive_github_delivery import (
    ReceiveWebhookDelivery,
    WebhookReceipt,
)
from app.modules.reviews.application.try_enqueue_webhook_run import (
    EnqueueResult,
    EnqueueStatus,
    describe_enqueue,
)
from tests.github_webhook_fakes import FakeReceiptUnitOfWork


def test_delivery_id_links_receipt_projection_and_enqueue(
    caplog: pytest.LogCaptureFixture,
) -> None:
    delivery_id = "deliv-chain-001"
    pr_id = uuid4()
    run_id = uuid4()
    now = datetime(2026, 12, 23, 9, 0, tzinfo=UTC)
    receipt = WebhookReceipt(
        delivery_id=delivery_id,
        event_name="pull_request",
        payload_json='{"action":"labeled"}',
        provider="github",
        received_at=now,
    )
    uow = FakeReceiptUnitOfWork()

    class _Dispatcher:
        async def execute(self, delivery: WebhookReceipt) -> InstallationDeliveryDispatchResult:
            detail = describe_enqueue(
                pr_id,
                "a" * 40,
                EnqueueResult(EnqueueStatus.ENQUEUED, run_id=run_id),
            )
            return InstallationDeliveryDispatchResult(
                InstallationDeliveryDispatchStatus.PROJECTED_PR,
                f"action=labeled {detail}",
            )

    receiver = ReceiveWebhookDelivery(
        provider="github",
        uow_factory=lambda: uow,
        dispatcher=_Dispatcher(),
        now=lambda: now,
    )

    async def scenario() -> None:
        assert await receiver.execute(receipt) == InstallationDeliveryDispatchStatus.PENDING
        assert await receiver.execute(receipt) == InstallationDeliveryDispatchStatus.DUPLICATE
        assert await receiver.replay_pending() == 1

    with caplog.at_level(logging.INFO):
        asyncio.run(scenario())

    lines = [r.getMessage() for r in caplog.records if delivery_id in r.getMessage()]
    assert len(lines) == 3
    assert f"GitHub webhook receipt {delivery_id} status=pending" in lines[0]
    assert f"GitHub webhook receipt {delivery_id} status=duplicate" in lines[1]
    assert (
        f"GitHub webhook delivery {delivery_id} event=pull_request status=projected_pr" in lines[2]
    )
    assert f"run={run_id}" in lines[2]
