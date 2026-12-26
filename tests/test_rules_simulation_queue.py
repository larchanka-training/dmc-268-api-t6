"""The ``review.simulation`` queue without a broker (#311 Part 4): message, delivery, topology."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, cast
from uuid import UUID

import aio_pika
import pytest
from aio_pika.abc import AbstractChannel, AbstractExchange, AbstractIncomingMessage

from app.modules.reviews.application.rules_simulation import RulesSimulationStatus
from app.modules.reviews.application.run_failures import RetryDelays
from app.modules.reviews.infrastructure import amqp

SIMULATION_ID = UUID("5a0d3c1e-7c55-4b7e-9d0a-2f6f0f1f6f11")
BODY = {
    "schema": "review.simulation/v1",
    "message_id": str(SIMULATION_ID),
    "simulation_id": str(SIMULATION_ID),
}


@dataclass
class Exchange:
    published: list[tuple[str, aio_pika.Message]] = field(default_factory=list)

    async def publish(self, message: aio_pika.Message, routing_key: str = "") -> None:
        self.published.append((routing_key, message))


def _publisher(exchange: Exchange) -> amqp.AmqpQueuePublisher:
    target = cast(AbstractExchange, exchange)
    return amqp.AmqpQueuePublisher(target, target)


@dataclass
class Delivery:
    body: bytes = json.dumps(BODY).encode()
    message_id: str = str(SIMULATION_ID)
    headers: dict[str, Any] = field(default_factory=dict)
    routing_key: str = "review.simulation"
    priority: int = 0
    settled: list[str] = field(default_factory=list)

    async def ack(self) -> None:
        self.settled.append("ack")

    async def nack(self, *, requeue: bool) -> None:
        self.settled.append(f"nack requeue={requeue}")


def _deliver(
    delivery: Delivery, exchange: Exchange, result: RulesSimulationStatus | Exception | None
) -> list[UUID]:
    seen: list[UUID] = []

    async def handler(simulation_id: UUID) -> RulesSimulationStatus | None:
        seen.append(simulation_id)
        if isinstance(result, Exception):
            raise result
        return result

    asyncio.run(
        amqp.handle_simulation_delivery(
            cast(AbstractIncomingMessage, delivery), handler, _publisher(exchange)
        )
    )
    return seen


def test_a_simulation_is_published_as_a_persistent_pointer() -> None:
    exchange = Exchange()

    asyncio.run(_publisher(exchange).publish_simulation(SIMULATION_ID))

    [(routing_key, message)] = exchange.published
    assert routing_key == "review.simulation"
    assert json.loads(message.body) == BODY
    assert message.message_id == str(SIMULATION_ID)
    assert message.delivery_mode is aio_pika.DeliveryMode.PERSISTENT


@pytest.mark.parametrize(
    "result", [RulesSimulationStatus.SUCCEEDED, RulesSimulationStatus.FAILED, None]
)
def test_a_delivery_is_acked_whatever_became_of_the_simulation(
    result: RulesSimulationStatus | None,
) -> None:
    delivery, exchange = Delivery(), Exchange()

    assert _deliver(delivery, exchange, result) == [SIMULATION_ID]
    assert (delivery.settled, exchange.published) == (["ack"], [])


@pytest.mark.parametrize(
    "body",
    [b"not json", json.dumps({**BODY, "schema": "review.simulation/v2"}).encode()],
    ids=["malformed", "unknown-major"],
)
def test_a_message_outside_the_contract_is_dead_lettered(body: bytes) -> None:
    delivery = Delivery(body=body)

    assert _deliver(delivery, Exchange(), None) == []
    assert delivery.settled == ["nack requeue=False"]


def test_an_error_before_the_outcome_is_stored_redelivers_the_message(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(amqp, "REQUEUE_ERROR_DELAY_SECONDS", 0)
    delivery, exchange = Delivery(), Exchange()

    with caplog.at_level(logging.ERROR):
        _deliver(delivery, exchange, RuntimeError("database is down"))

    [(routing_key, copy)] = exchange.published
    assert (routing_key, copy.headers["x-attempt"], delivery.settled) == (
        "review.simulation",
        1,
        ["ack"],
    )


def test_the_queue_is_declared_with_the_review_topology() -> None:
    """The API declares it too: a message published before the worker starts is not lost."""
    declared: dict[str, dict[str, Any]] = {}
    bound: list[tuple[str, str]] = []

    class Queue:
        def __init__(self, name: str) -> None:
            self.name = name

        async def bind(self, exchange: str, routing_key: str = "") -> None:
            bound.append((exchange, routing_key))

    class Channel:
        async def declare_exchange(self, name: str, *_: object, durable: bool) -> str:
            return name

        async def declare_queue(self, name: str, **options: Any) -> Queue:
            declared[name] = options
            return Queue(name)

    asyncio.run(amqp.declare_topology(cast(AbstractChannel, Channel()), RetryDelays()))

    assert declared["review.simulation"] == {
        "durable": True,
        "arguments": {"x-dead-letter-exchange": "reviews.dlx"},
    }
    assert ("reviews", "review.simulation") in bound
