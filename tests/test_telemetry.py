"""Traces and JSON logs with ``run_id`` (#395, docs/MONITORING.md §11).

The data boundary is the one the monitoring roles keep (#186 AC4): request and response bodies of
``run_actions``, ``runs.review_body`` and diffs never reach a span or a log line.
"""

from __future__ import annotations

import asyncio
import gzip
import io
import json
import logging
import os
import subprocess
import sys
import textwrap
import threading
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, cast
from uuid import UUID

import aio_pika
import pytest
from aio_pika.abc import AbstractExchange, AbstractIncomingMessage
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, Status, StatusCode
from pydantic import TypeAdapter, ValidationError

import app.modules.reviews.infrastructure.amqp as amqp
import app.webhook_worker as webhook_worker
from app.common.infrastructure import telemetry
from app.common.infrastructure.telemetry import (
    JsonFormatter,
    TracingMiddleware,
    bind_run_id,
    configure_logging,
    configure_tracing,
    record_step_span,
)
from app.modules.integrations.webhooks.application.receive_github_delivery import (
    ReplayBatchResult,
)
from app.modules.reviews.application.handle_review_run import ClaimedAttempt, DeliveryOutcome
from app.modules.reviews.application.publish_cancellation_signals import (
    PublishCancellationSignals,
)
from app.modules.reviews.application.publish_run_review import PublishError, PublishRunReview
from app.modules.reviews.application.queue_messages import ReviewPublishPointer
from app.modules.reviews.application.reconcile_runs import ReconcileRuns
from app.modules.reviews.application.rerun_run import RerunOutcome, RerunResult, RerunRun
from app.modules.reviews.application.run_delivery import RunDeliveryPointer
from app.modules.reviews.application.try_enqueue_webhook_run import TryEnqueueWebhookRun
from app.modules.reviews.infrastructure.run_action_records import insert_run_action
from app.webhook_worker import WebhookReplayProvider
from tests.telemetry_fakes import reset_global_tracer_provider
from tests.test_queue_messages import RUN, Delivery, pending
from tests.test_review_run_worker import FakeRun, handler

pytest_plugins = ("tests.telemetry_fakes",)

DIFF = "@@ -1 +1 @@\n-secret_old\n+secret_new"
REVIEW_BODY = "Review body: the token leaks in line 3"
STARTED = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)


def _texts(span: ReadableSpan) -> str:
    values = [span.name, span.status.description or "", *map(str, (span.attributes or {}).values())]
    for event in span.events:
        values.extend(map(str, (event.attributes or {}).values()))
    return "\n".join(values)


# --- export switch ----------------------------------------------------------------------------


def test_without_an_endpoint_tracing_stays_off_and_nothing_is_exported() -> None:
    reset_global_tracer_provider()
    try:
        assert configure_tracing("worker", {}) is None
        assert configure_tracing("worker", {"OTEL_EXPORTER_OTLP_ENDPOINT": "  "}) is None
        assert not isinstance(trace.get_tracer_provider(), TracerProvider)
        with telemetry.tracer().start_as_current_span("noop") as span:
            assert not span.get_span_context().is_valid
    finally:
        reset_global_tracer_provider()


def test_with_an_endpoint_spans_go_to_the_otlp_path(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    class Exporter(InMemorySpanExporter):
        def __init__(self, *, endpoint: str, timeout: int) -> None:
            super().__init__()
            seen.append(endpoint)

    monkeypatch.setattr(
        "opentelemetry.exporter.otlp.proto.http.trace_exporter.OTLPSpanExporter", Exporter
    )
    reset_global_tracer_provider()
    try:
        provider = configure_tracing("api", {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://tempo:4318/"})
        assert provider is not None
        assert seen == ["http://tempo:4318/v1/traces"]
        assert provider.resource.attributes["service.name"] == "api"
        telemetry.shutdown_tracing(provider)
    finally:
        reset_global_tracer_provider()


# --- data boundary ----------------------------------------------------------------------------


def test_the_exporter_drops_every_attribute_outside_the_allowlist(
    spans: InMemorySpanExporter,
) -> None:
    with telemetry.tracer().start_as_current_span(
        "llm.call",
        attributes={
            "run_id": str(RUN),
            "dmc.tool": "llm.call",
            "request": DIFF,
            "http.url": "https://api.github.com/repos/o/r/pulls/7?token=x",
            "db.statement": f"UPDATE runs SET review_body = '{REVIEW_BODY}'",
        },
    ) as span:
        span.add_event("log", {"body": REVIEW_BODY, "exception.type": "ValueError"})
        span.record_exception(ValueError(REVIEW_BODY))

    [exported] = spans.get_finished_spans()
    assert dict(exported.attributes or {}) == {"run_id": str(RUN), "dmc.tool": "llm.call"}
    assert dict(exported.events[0].attributes or {}) == {"exception.type": "ValueError"}
    # ``record_exception`` of the SDK: its stack is text with messages, dropped at export.
    exception = exported.events[1].attributes or {}
    assert exception["exception.type"] == "ValueError"
    assert "exception.message" not in exception and "exception.stacktrace" not in exception
    text = _texts(exported)
    for leaked in (DIFF, REVIEW_BODY, "token=x"):
        assert leaked not in text


@dataclass
class FakeSession:
    """Just enough of ``AsyncSession`` for ``insert_run_action``: attempt 2, no earlier steps."""

    scalars: list[Any] = field(default_factory=lambda: [2, 4])
    added: list[Any] = field(default_factory=list)

    async def scalar(self, _statement: Any) -> Any:
        return self.scalars.pop(0)

    def add(self, row: Any) -> None:
        self.added.append(row)

    async def flush(self) -> None:
        return None

    async def execute(self, _statement: Any) -> None:
        return None


@pytest.mark.parametrize(
    ("response", "status", "error_type"),
    [
        ({"files": [{"filename": "a.py", "patch": DIFF}]}, StatusCode.UNSET, None),
        ({"error": {"type": "VcsTimeout", "message": DIFF}}, StatusCode.ERROR, "VcsTimeout"),
        ({"error": {"class": "llm_timeout", "http_status": 504}}, StatusCode.ERROR, "llm_timeout"),
    ],
)
def test_each_run_action_row_is_a_step_span_without_its_request_or_response(
    spans: InMemorySpanExporter,
    response: dict[str, Any],
    status: StatusCode,
    error_type: str | None,
) -> None:
    session = FakeSession()

    asyncio.run(
        insert_run_action(
            cast(Any, session),
            run_id=RUN,
            tool="vcs.fetch_diff",
            request={"pr_number": 7, "patch": DIFF, "review_body": REVIEW_BODY},
            response=response,
            started_at=STARTED,
            duration_ms=1500,
        )
    )

    [span] = spans.get_finished_spans()
    assert span.name == "vcs.fetch_diff"
    expected: dict[str, Any] = {
        "run_id": str(RUN),
        "dmc.tool": "vcs.fetch_diff",
        "dmc.step.index": 5,
        "dmc.attempt": 2,
    }
    if error_type is not None:
        expected["error.type"] = error_type
    assert dict(span.attributes or {}) == expected
    assert span.status.status_code is status
    assert span.end_time is not None and span.start_time is not None
    assert span.end_time - span.start_time == 1_500_000_000
    assert DIFF not in _texts(span) and REVIEW_BODY not in _texts(span)


# --- RabbitMQ: one trace from publisher to worker ----------------------------------------------


@dataclass
class Exchange:
    published: list[aio_pika.Message] = field(default_factory=list)

    async def publish(self, message: aio_pika.Message, routing_key: str = "") -> None:
        self.published.append(message)


def test_the_run_message_carries_the_trace_and_the_worker_continues_it(
    spans: InMemorySpanExporter, caplog: pytest.LogCaptureFixture
) -> None:
    exchange = Exchange()
    publisher = amqp.AmqpQueuePublisher(
        cast(AbstractExchange, exchange), cast(AbstractExchange, exchange)
    )
    asyncio.run(publisher.publish_confirmed(pending()))
    [message] = exchange.published
    assert message.headers is not None
    assert str(message.headers["traceparent"]).startswith("00-")

    run_ids: list[str | None] = []

    async def handler(pointer: RunDeliveryPointer) -> DeliveryOutcome:
        run_ids.append(telemetry.current_run_id())
        record_step_span(
            run_id=pointer.run_id,
            tool="context.build",
            index=0,
            attempt=1,
            error_type=None,
            started_at=STARTED,
            duration_ms=10,
        )
        return DeliveryOutcome.ACK

    delivery = Delivery(message.body, headers=dict(message.headers))

    async def deliver() -> None:
        # One task: the binding of the delivery is reset when it ends.
        assert telemetry.current_run_id() is None
        await amqp.handle_run_delivery(cast(AbstractIncomingMessage, delivery), handler, publisher)
        assert telemetry.current_run_id() is None

    asyncio.run(deliver())

    assert delivery.acked
    assert run_ids == [str(RUN)]
    by_name = {span.name: span for span in spans.get_finished_spans()}
    produced, consumed, step = (
        by_name["review.run.fast publish"],
        by_name["review.run"],
        by_name["context.build"],
    )
    assert produced.kind is SpanKind.PRODUCER and consumed.kind is SpanKind.CONSUMER
    assert {produced.context.trace_id, step.context.trace_id} == {consumed.context.trace_id}
    assert consumed.parent is not None and consumed.parent.span_id == produced.context.span_id
    assert step.parent is not None and step.parent.span_id == consumed.context.span_id
    assert (consumed.attributes or {})["run_id"] == str(RUN)
    assert (consumed.attributes or {})["dmc.outcome"] == "ack"


def test_an_exception_in_the_worker_is_an_error_span_with_the_run_id(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(amqp, "REQUEUE_ERROR_DELAY_SECONDS", 0)
    exchange = Exchange()
    publisher = amqp.AmqpQueuePublisher(
        cast(AbstractExchange, exchange), cast(AbstractExchange, exchange)
    )

    async def handler(pointer: RunDeliveryPointer) -> DeliveryOutcome:
        raise RuntimeError("provider exploded")

    body = json.dumps(amqp.run_message_body(pending())).encode()
    asyncio.run(
        amqp.handle_run_delivery(cast(AbstractIncomingMessage, Delivery(body)), handler, publisher)
    )

    [consumed] = [span for span in spans.get_finished_spans() if span.name == "review.run"]
    assert consumed.status.status_code is StatusCode.ERROR
    assert (consumed.attributes or {})["run_id"] == str(RUN)
    assert (consumed.attributes or {})["error.type"] == "RuntimeError"
    [event] = consumed.events
    assert event.name == "exception"
    assert (event.attributes or {})["exception.type"] == "RuntimeError"


def test_a_dead_lettered_run_is_an_error_span(spans: InMemorySpanExporter) -> None:
    async def handler(pointer: RunDeliveryPointer) -> DeliveryOutcome:
        return DeliveryOutcome.DEAD_LETTER

    exchange = Exchange()
    publisher = amqp.AmqpQueuePublisher(
        cast(AbstractExchange, exchange), cast(AbstractExchange, exchange)
    )
    body = json.dumps(amqp.run_message_body(pending())).encode()
    asyncio.run(
        amqp.handle_run_delivery(cast(AbstractIncomingMessage, Delivery(body)), handler, publisher)
    )

    [consumed] = spans.get_finished_spans()
    assert consumed.status.status_code is StatusCode.ERROR
    assert (consumed.attributes or {})["dmc.outcome"] == "dead_letter"


# --- API ------------------------------------------------------------------------------------


def _api() -> FastAPI:
    api = FastAPI()
    api.add_middleware(TracingMiddleware)

    @api.get("/healthcheck")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @api.get("/api/runs/{run_id}")
    def run(run_id: UUID) -> dict[str, str]:
        return {"id": str(run_id)}

    @api.get("/boom")
    def boom() -> None:
        raise RuntimeError("boom")

    return api


def test_the_api_span_has_the_route_template_and_status_not_the_url(
    spans: InMemorySpanExporter,
) -> None:
    client = TestClient(_api(), raise_server_exceptions=False)
    assert client.get("/healthcheck").status_code == 200
    assert client.get(f"/api/runs/{RUN}?token=secret").status_code == 200
    assert client.get("/boom").status_code == 500

    ok, failed = spans.get_finished_spans()
    assert ok.name == "GET /api/runs/{run_id}"
    assert ok.kind is SpanKind.SERVER
    assert dict(ok.attributes or {}) == {
        "http.request.method": "GET",
        "http.route": "/api/runs/{run_id}",
        "http.response.status_code": 200,
    }
    assert str(RUN) not in _texts(ok) and "secret" not in _texts(ok)
    assert failed.status.status_code is StatusCode.ERROR
    assert (failed.attributes or {})["error.type"] == "RuntimeError"
    assert (failed.attributes or {})["http.response.status_code"] == 500


# --- JSON logs ------------------------------------------------------------------------------


def _record(message: str, *args: object, **extra: Any) -> logging.LogRecord:
    record = logging.LogRecord("app.worker", logging.INFO, __file__, 1, message, args, None)
    record.__dict__.update(extra)
    return record


def test_a_log_line_is_json_with_the_run_id_of_the_delivery_and_no_extra_fields(
    spans: InMemorySpanExporter,
) -> None:
    formatter = JsonFormatter("worker")
    with bind_run_id(RUN), telemetry.tracer().start_as_current_span("review.run") as span:
        line = formatter.format(
            _record("Run %s is published", "r-1", request={"patch": DIFF}, body=REVIEW_BODY)
        )
        trace_id = format(span.get_span_context().trace_id, "032x")

    entry = json.loads(line)
    assert entry["run_id"] == str(RUN)
    assert entry["trace_id"] == trace_id
    assert entry["message"] == "Run r-1 is published"
    assert {"ts", "level", "service", "logger", "span_id"} <= entry.keys()
    assert DIFF not in line and REVIEW_BODY not in line
    assert "run_id" not in json.loads(formatter.format(_record("idle")))


def test_an_exception_log_line_names_the_error_type() -> None:
    """Only ``extra`` and the text of the record are checked here; exception texts below."""
    formatter = JsonFormatter("api")
    try:
        raise ValueError("bad")
    except ValueError:
        record = _record("failed")
        record.exc_info = sys.exc_info()

    entry = json.loads(formatter.format(record))
    assert entry["error_type"] == "ValueError"
    assert "Traceback" in entry["exc_info"]


def test_configure_logging_routes_uvicorn_through_one_json_handler() -> None:
    root = logging.getLogger()
    before = list(root.handlers)
    uvicorn = logging.getLogger("uvicorn.access")
    uvicorn.addHandler(logging.StreamHandler())
    uvicorn.propagate = False
    try:
        configure_logging("api")
        configure_logging("api")
        ours = [handler for handler in root.handlers if handler.get_name() == "dmc-json"]
        assert len(ours) == 1
        assert isinstance(ours[0].formatter, JsonFormatter)
        assert uvicorn.handlers == [] and uvicorn.propagate
    finally:
        for handler in list(root.handlers):
            if handler not in before:
                root.removeHandler(handler)


# --- error tracking -------------------------------------------------------------------------


@pytest.fixture
def span_errors() -> Iterator[None]:
    root = logging.getLogger()
    tracked = telemetry.SpanErrorHandler()
    root.addHandler(tracked)
    yield
    root.removeHandler(tracked)


def test_a_caught_pipeline_exception_reaches_the_span_of_the_run(
    spans: InMemorySpanExporter, span_errors: None
) -> None:
    """The handler classifies a pipeline error into a failed or retried run instead of raising."""

    def failing(claimed: ClaimedAttempt) -> bool:
        raise RuntimeError(f"postprocess failed on {REVIEW_BODY}")

    async def deliver() -> None:
        with telemetry.consume_span("review.run", {}, RUN):
            await handler(FakeRun(), failing).execute(RUN)

    asyncio.run(deliver())

    [consumed] = spans.get_finished_spans()
    assert consumed.status.status_code is StatusCode.ERROR
    assert (consumed.attributes or {})["error.type"] == "RuntimeError"
    [event] = consumed.events
    exception = event.attributes or {}
    assert exception["exception.type"] == "RuntimeError"
    stack = str(exception["exception.stacktrace"])
    assert stack.startswith("Traceback") and "in failing" in stack
    assert "exception.message" not in exception
    assert REVIEW_BODY not in stack


def test_a_logged_exception_is_recorded_once_per_span(
    spans: InMemorySpanExporter, span_errors: None
) -> None:
    log = logging.getLogger("app.test")
    with telemetry.tracer().start_as_current_span("review.run") as span:
        try:
            raise ValueError("once")
        except ValueError as error:
            telemetry.mark_error(span, error)
            log.exception("failed")
        log.error("no exception here")

    [exported] = spans.get_finished_spans()
    assert [event.name for event in exported.events] == ["exception"]


def test_run_id_from_the_call_site_reaches_api_and_webhook_worker_lines() -> None:
    formatter = JsonFormatter("webhook-worker")
    record = _record("Run publication remains pending", run_id=str(RUN), error_type="Timeout")

    entry = json.loads(formatter.format(record))
    assert entry["run_id"] == str(RUN)
    assert entry["error_type"] == "Timeout"


def test_a_publication_binds_the_run_id_for_its_log_lines(spans: InMemorySpanExporter) -> None:
    seen: list[str | None] = []

    class Recording(Exchange):
        async def publish(self, message: aio_pika.Message, routing_key: str = "") -> None:
            seen.append(telemetry.current_run_id())

    publisher = amqp.AmqpQueuePublisher(
        cast(AbstractExchange, Recording()), cast(AbstractExchange, Recording())
    )
    asyncio.run(publisher.publish_confirmed(pending()))

    assert seen == [str(RUN)]


# --- the boundary through the production wiring (R1-01…R1-05) ----------------------------------

SECRET = "DIFFSECRET-7f3a"


def _pydantic_error() -> None:
    TypeAdapter(str).validate_python({"diff": SECRET})


def _pydantic_cause() -> None:
    try:
        _pydantic_error()
    except ValidationError as error:
        raise ValueError("the review output is invalid") from error


def _multiline_message() -> None:
    raise RuntimeError(f"hunk failed:\n  +{SECRET} added line")


def _implicit_context() -> None:
    try:
        raise KeyError(SECRET)
    except KeyError:
        raise ValueError(SECRET)  # noqa: B904 - the implicit __context__ is the case under test


def _task_group() -> None:
    async def fail() -> None:
        raise ValueError(SECRET)

    async def run() -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(fail())

    asyncio.run(run())


def _raised(raise_it: Callable[[], None]) -> BaseException:
    try:
        raise_it()
    except BaseException as error:
        return error
    raise AssertionError("did not raise")


ERRORS = pytest.mark.parametrize(
    "raise_it",
    [_pydantic_error, _pydantic_cause, _multiline_message, _implicit_context, _task_group],
    ids=["pydantic", "pydantic-cause", "multiline", "context", "exception-group"],
)


@pytest.fixture
def wired() -> Iterator[Callable[[], list[ReadableSpan]]]:
    """``configure_tracing`` as the services call it, with an in-memory exporter behind it."""
    exporter = InMemorySpanExporter()
    reset_global_tracer_provider()
    provider = configure_tracing("worker", {}, exporter=exporter)
    assert provider is not None

    def exported() -> list[ReadableSpan]:
        provider.force_flush()
        return list(exporter.get_finished_spans())

    yield exported
    provider.shutdown()
    reset_global_tracer_provider()


def test_the_production_exporter_drops_attributes_outside_the_allowlist(
    wired: Callable[[], list[ReadableSpan]],
) -> None:
    with telemetry.tracer().start_as_current_span("llm.call", attributes={"request": SECRET}):
        pass

    [span] = wired()
    assert dict(span.attributes or {}) == {}


def _assert_stack_complete(raise_it: Callable[[], None], stack: str) -> None:
    if raise_it is _pydantic_cause:
        assert "ValidationError" in stack
        assert "The above exception was the direct cause of:" in stack
    elif raise_it is _implicit_context:
        assert "KeyError" in stack
        assert "During handling of the above exception, another occurred:" in stack
    elif raise_it is _task_group:
        assert "ExceptionGroup" in stack
        assert "+-- 1" in stack
        assert "ValueError" in stack


@ERRORS
def test_an_error_on_a_span_leaves_only_its_types_and_frames(
    wired: Callable[[], list[ReadableSpan]], raise_it: Callable[[], None]
) -> None:
    error = _raised(raise_it)
    with telemetry.tracer().start_as_current_span("review.run") as span:
        telemetry.mark_error(span, error)

    [exported] = wired()
    assert SECRET not in _texts(exported)
    assert exported.status.description == type(error).__name__
    [event] = exported.events
    stack = str((event.attributes or {})["exception.stacktrace"])
    assert 'File "' in stack and type(error).__qualname__ in stack
    _assert_stack_complete(raise_it, stack)


@ERRORS
def test_an_error_in_a_json_log_line_leaves_only_its_types_and_frames(
    raise_it: Callable[[], None],
) -> None:
    error = _raised(raise_it)
    record = _record("Run %s attempt failed: %s", RUN, "internal_error")
    record.exc_info = (type(error), error, error.__traceback__)

    line = JsonFormatter("worker").format(record)
    assert SECRET not in line
    entry = json.loads(line)
    assert entry["error_type"] == type(error).__name__
    assert 'File "' in entry["exc_info"]
    _assert_stack_complete(raise_it, entry["exc_info"])


def test_a_status_description_leaves_only_as_a_type_name(
    wired: Callable[[], list[ReadableSpan]],
) -> None:
    exchange = Exchange()

    class Failing(Exchange):
        async def publish(self, message: aio_pika.Message, routing_key: str = "") -> None:
            raise ConnectionError(f"confirm failed for body: {SECRET}")

    publisher = amqp.AmqpQueuePublisher(
        cast(AbstractExchange, Failing()), cast(AbstractExchange, exchange)
    )
    with pytest.raises(ConnectionError):
        asyncio.run(publisher.publish_confirmed(pending()))
    with telemetry.tracer().start_as_current_span("direct") as span:
        span.set_status(Status(StatusCode.ERROR, f"failed: {SECRET}"))

    published, direct = wired()
    assert published.status.status_code is StatusCode.ERROR
    assert published.status.description == "ConnectionError"
    assert direct.status.status_code is StatusCode.ERROR and direct.status.description is None
    assert SECRET not in _texts(published) + _texts(direct)


def test_configure_logging_installs_the_span_error_handler_and_quiets_httpx() -> None:
    configure_logging("worker")

    handlers = {handler.get_name(): handler for handler in logging.getLogger().handlers}
    assert isinstance(handlers["dmc-span-errors"], telemetry.SpanErrorHandler)
    assert handlers["dmc-span-errors"].level == logging.ERROR
    assert logging.getLogger("httpx").level == logging.WARNING


def test_a_failure_without_an_exception_marks_the_span_by_its_error_type(
    spans: InMemorySpanExporter, span_errors: None
) -> None:
    log = logging.getLogger("app.test")
    with telemetry.tracer().start_as_current_span("review.run"):
        log.error("Run %s attempt failed", RUN, extra={"error_type": "deadline_exceeded"})

    [exported] = spans.get_finished_spans()
    assert exported.status.status_code is StatusCode.ERROR
    assert (exported.attributes or {})["error.type"] == "deadline_exceeded"


def test_a_5xx_answer_without_an_exception_is_an_error_span(spans: InMemorySpanExporter) -> None:
    api = FastAPI()

    @api.get("/busy")
    def busy() -> JSONResponse:
        return JSONResponse({}, status_code=503)

    api.add_middleware(TracingMiddleware)
    assert TestClient(api).request("PURGE", "/busy").status_code == 405
    assert TestClient(api).get("/busy").status_code == 503

    other, busy_span = spans.get_finished_spans()
    assert other.name == "_OTHER /busy"
    assert (other.attributes or {})["http.request.method"] == "_OTHER"
    assert busy_span.status.status_code is StatusCode.ERROR


def test_the_publish_message_carries_the_trace_and_its_consumer_continues_it(
    spans: InMemorySpanExporter,
) -> None:
    exchange = Exchange()
    publisher = amqp.AmqpQueuePublisher(
        cast(AbstractExchange, exchange), cast(AbstractExchange, exchange)
    )
    pointer = ReviewPublishPointer(RUN, "a" * 40, "b" * 64, "COMMENT")
    asyncio.run(publisher.publish_review(pointer))
    [message] = exchange.published
    seen: list[ReviewPublishPointer] = []

    async def handle(received: ReviewPublishPointer) -> None:
        seen.append(received)

    delivery = Delivery(message.body, headers=dict(message.headers or {}))
    asyncio.run(
        amqp.handle_publish_delivery(cast(AbstractIncomingMessage, delivery), handle, publisher)
    )

    assert seen == [pointer] and delivery.acked
    by_name = {span.name: span for span in spans.get_finished_spans()}
    produced, consumed = by_name["review.publish publish"], by_name["review.publish"]
    assert consumed.parent is not None and consumed.parent.span_id == produced.context.span_id


# --- entrypoints ----------------------------------------------------------------------------


def test_the_api_lifespan_configures_logs_and_traces_and_flushes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.main as api_main

    calls: list[str] = []
    monkeypatch.setattr(api_main, "configure_logging", lambda service: calls.append(service))
    monkeypatch.setattr(api_main, "configure_tracing", lambda service: calls.append(service))
    monkeypatch.setattr(api_main, "shutdown_tracing", lambda _: calls.append("flush"))

    with TestClient(api_main.app):
        assert calls == ["api", "api"]
    assert calls[-1] == "flush"
    assert TracingMiddleware in [cast(object, entry.cls) for entry in api_main.app.user_middleware]


def test_worker_main_configures_logs_and_traces_and_flushes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import app.worker as worker

    calls: list[str] = []
    monkeypatch.setattr(
        worker, "configure_logging", lambda service: calls.append(f"logs:{service}")
    )
    monkeypatch.setattr(worker, "configure_tracing", lambda service: calls.append(service))
    monkeypatch.setattr(worker, "shutdown_tracing", lambda _: calls.append("flush"))
    monkeypatch.setattr(worker, "run_with_signals", lambda _: calls.append("run"))

    worker.main()

    assert calls == ["logs:worker", "worker", "run", "flush"]


def test_a_failed_webhook_pass_is_an_error_span_without_its_message(
    spans: InMemorySpanExporter,
) -> None:
    class Failing:
        async def replay_batch(self, *, limit: int = 100) -> ReplayBatchResult:
            raise RuntimeError(SECRET)

        async def purge_finished(self) -> int:
            raise RuntimeError(SECRET)

    receiver = Failing()
    assert asyncio.run(webhook_worker._scan_once(WebhookReplayProvider("gitlab", receiver))) is None
    assert asyncio.run(webhook_worker.purge_once(receiver, provider="gitlab")) == 0

    replay, purge = spans.get_finished_spans()
    for span in (replay, purge):
        assert span.status.status_code is StatusCode.ERROR
        assert (span.attributes or {})["error.type"] == "RuntimeError"
        assert (span.attributes or {})["dmc.provider"] == "gitlab"
        assert SECRET not in _texts(span)
    assert (replay.name, purge.name) == ("webhook.replay", "webhook.purge")


def test_sigterm_stops_the_webhook_worker_and_flushes_the_traces() -> None:
    payloads: list[bytes] = []

    class Collector(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length)
            if self.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            if self.path == "/v1/traces":
                payloads.append(raw)
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Collector)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("GITHUB_", "GITLAB_", "BITBUCKET_"))
        and key not in ("REDIS_URL", "WORKER_HEARTBEAT_FILE")
    }
    env.update(
        {
            "DATABASE_URL": "postgresql+psycopg://app:app@127.0.0.1:5432/app",
            "RABBITMQ_URL": "amqp://app:app@127.0.0.1:5672/",
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{port}",
        }
    )
    program = textwrap.dedent(
        """
        import asyncio
        import json
        import os
        import signal
        import app.webhook_worker as worker
        from app.common.infrastructure.telemetry import PROVIDER, job_span

        events = []

        class Resources:
            async def aclose(self):
                events.append("resources_closed")

        class Publisher:
            def __init__(self, url):
                pass
            async def aclose(self):
                events.append("publisher_closed")

        async def fake_listen(database_url, wake):
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                events.append("listen_cancelled")
                raise

        async def fake_sweep(providers, wake, **kwargs):
            with job_span("webhook.replay", {PROVIDER: "github"}):
                pass
            await asyncio.sleep(0.05)
            os.kill(os.getpid(), signal.SIGTERM)
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                events.append("sweep_cancelled")
                raise

        worker.ReviewsApiResources.from_database_url = classmethod(lambda cls, url: Resources())
        worker.LazyAmqpPublisher = Publisher
        worker.listen_forever = fake_listen
        worker.sweep_providers_forever = fake_sweep
        worker.main()
        print("EVENTS:" + json.dumps(events), flush=True)
        """
    )
    try:
        result = subprocess.run(
            [sys.executable, "-c", program],
            env=env,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
    finally:
        server.shutdown()
        server.server_close()

    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    event_line = next(line for line in result.stdout.splitlines() if line.startswith("EVENTS:"))
    events = json.loads(event_line.removeprefix("EVENTS:"))
    assert "sweep_cancelled" in events and "listen_cancelled" in events
    assert "publisher_closed" in events and "resources_closed" in events
    cancelled_at = max(events.index("sweep_cancelled"), events.index("listen_cancelled"))
    closed_at = min(events.index("publisher_closed"), events.index("resources_closed"))
    assert cancelled_at < closed_at
    combined = b"".join(payloads)
    assert b"webhook.replay" in combined and b"webhook-worker" in combined


# --- run_id of the real call sites outside a delivery ------------------------------------------


def _pending_lines(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    formatter = JsonFormatter("api")
    return [
        json.loads(formatter.format(record))
        for record in caplog.records
        if "remains pending" in record.getMessage()
    ]


def test_a_rerun_whose_publication_failed_logs_its_run_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from tests import test_run_detail as detail

    repository = detail.Reruns(RerunResult(RerunOutcome.CREATED, detail.pending(detail.OTHER)))
    with caplog.at_level(logging.ERROR):
        asyncio.run(
            RerunRun(
                lambda: repository, repository, detail.Publisher(fail=True), lambda: detail.NOW
            ).execute(detail.RUN)
        )

    [entry] = _pending_lines(caplog)
    assert entry["run_id"] == str(detail.OTHER)
    assert "broker down" not in json.dumps(entry)


def test_a_webhook_run_whose_publication_failed_logs_its_run_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from tests import test_github_run_trigger as trigger

    uow = trigger.Uow()
    use_case = TryEnqueueWebhookRun(
        eligibility=trigger.Eligibility(),
        uow_factory=lambda: uow,
        publisher=trigger.Publisher(uow, fail=True),
        now=lambda: trigger._NOW,
    )
    with caplog.at_level(logging.ERROR):
        asyncio.run(use_case.execute(trigger._PR, trigger._HEAD))

    [entry] = _pending_lines(caplog)
    assert entry["run_id"] == str(trigger._RUN)


def _capture_configured_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[io.StringIO]:
    root = logging.getLogger()
    before = list(root.handlers)
    buffer = io.StringIO()
    monkeypatch.setattr(sys, "stderr", buffer)
    monkeypatch.setattr(logging, "raiseExceptions", True)
    configure_logging("worker")
    try:
        yield buffer
    finally:
        for handler in list(root.handlers):
            if handler not in before:
                root.removeHandler(handler)


def test_span_error_handler_failure_does_not_leak_exception_text_to_stderr(
    spans: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(span: object, error: BaseException) -> None:
        raise RuntimeError(f"tracker broke on {SECRET}")

    monkeypatch.setattr(telemetry, "mark_error", broken)
    buffer_cm = _capture_configured_logging(monkeypatch)
    buffer = next(buffer_cm)
    try:
        with telemetry.tracer().start_as_current_span("review.run"):
            try:
                _pydantic_cause()
            except ValueError:
                logging.getLogger("app.test").exception("Run failed")
    finally:
        next(buffer_cm, None)

    stderr = buffer.getvalue()
    assert SECRET not in stderr
    assert "input_value" not in stderr
    assert "--- Logging error ---" not in stderr
    entries = [json.loads(line) for line in stderr.splitlines() if line.strip()]
    assert any(entry["message"] == "Run failed" for entry in entries)


def test_json_formatter_failure_does_not_leak_exception_text_to_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(error: BaseException) -> str:
        raise RecursionError(f"too deep on {SECRET}")

    monkeypatch.setattr(telemetry, "safe_stack", broken)
    buffer_cm = _capture_configured_logging(monkeypatch)
    buffer = next(buffer_cm)
    try:
        try:
            _pydantic_cause()
        except ValueError:
            logging.getLogger("app.test").exception("Run failed")
    finally:
        next(buffer_cm, None)

    stderr = buffer.getvalue()
    assert SECRET not in stderr
    assert "input_value" not in stderr
    assert "--- Logging error ---" not in stderr
    entry = json.loads(stderr.strip())
    assert entry["message"] == "log formatting failed"
    assert entry["error_type"] == "RecursionError"


def test_non_type_name_error_type_is_normalized_to_error(
    wired: Callable[[], list[ReadableSpan]], span_errors: None
) -> None:
    bad = f"bad: {SECRET}"
    log = logging.getLogger("app.test")
    with telemetry.tracer().start_as_current_span("direct") as span:
        span.set_attribute("error.type", bad)
    record_step_span(
        run_id=RUN,
        tool="llm.call",
        index=0,
        attempt=1,
        error_type=bad,
        started_at=STARTED,
        duration_ms=10,
    )
    record_step_span(
        run_id=RUN,
        tool="github.publish_review",
        index=1,
        attempt=1,
        error_type="http_502",
        started_at=STARTED,
        duration_ms=10,
    )
    with telemetry.tracer().start_as_current_span("from_log"):
        log.error("failed", extra={"error_type": bad})
    with telemetry.tracer().start_as_current_span("from_log_ok"):
        log.error("deadline", extra={"error_type": "deadline_exceeded"})

    direct, step_bad, step_ok, log_bad, log_ok = wired()
    assert (direct.attributes or {})["error.type"] == "error"
    assert (step_bad.attributes or {})["error.type"] == "error"
    assert step_bad.status.description == "error"
    assert (step_ok.attributes or {})["error.type"] == "http_502"
    assert (log_bad.attributes or {})["error.type"] == "error"
    assert log_bad.status.description == "error"
    assert (log_ok.attributes or {})["error.type"] == "deadline_exceeded"
    for exported in (direct, step_bad, log_bad):
        assert SECRET not in _texts(exported)

    formatter = JsonFormatter("worker")
    bad_line = formatter.format(_record("failed", error_type=bad))
    assert json.loads(bad_line)["error_type"] == "error"
    assert SECRET not in bad_line
    ok_line = formatter.format(_record("failed", error_type="http_502"))
    assert json.loads(ok_line)["error_type"] == "http_502"


@pytest.mark.parametrize(
    ("http_status", "expected_error_type"),
    [(403, "http_403"), (None, "error")],
)
def test_failed_publication_records_http_status_as_step_error_type(
    spans: InMemorySpanExporter, http_status: int | None, expected_error_type: str
) -> None:
    from tests import publish_run_review_fakes as pub

    class RecordingTrace:
        async def record(
            self,
            run_id: UUID,
            tool: str,
            request: dict[str, Any],
            response: Any,
            started_at: datetime,
            duration_ms: int,
        ) -> None:
            await insert_run_action(
                cast(Any, FakeSession()),
                run_id=run_id,
                tool=tool,
                request=request,
                response=response,
                started_at=started_at,
                duration_ms=duration_ms,
            )

    async def no_sleep(_seconds: float) -> None:
        return None

    store = pub.Store(pub.context())
    reviews = pub.Reviews([PublishError("forbidden", f"denied: {SECRET}", http_status=http_status)])
    asyncio.run(
        PublishRunReview(
            uow_factory=lambda: pub.Uow(store),
            reviews=reviews,
            check_runs=pub.CheckRuns(),
            trace=RecordingTrace(),
            sleep=no_sleep,
            now=lambda: pub.NOW,
        ).execute(pub.POINTER)
    )

    [exported] = spans.get_finished_spans()
    assert exported.name == "github.publish_review"
    assert exported.status.status_code is StatusCode.ERROR
    assert (exported.attributes or {})["error.type"] == expected_error_type
    assert SECRET not in _texts(exported)


def test_consume_span_filters_non_string_carrier_entries(spans: InMemorySpanExporter) -> None:
    with telemetry.consume_span("review.run", {"traceparent": 123, "x-bytes": b"raw"}, RUN):
        pass

    exchange = Exchange()
    publisher = amqp.AmqpQueuePublisher(
        cast(AbstractExchange, exchange), cast(AbstractExchange, exchange)
    )
    asyncio.run(publisher.publish_confirmed(pending()))
    valid_tp = str((exchange.published[0].headers or {})["traceparent"])
    with telemetry.consume_span(
        "review.run", {"traceparent": valid_tp, "x-int": 42, "x-bytes": b"raw"}, RUN
    ):
        pass

    _, produced, continued = spans.get_finished_spans()
    assert continued.context.trace_id == produced.context.trace_id
    assert continued.parent is not None and continued.parent.span_id == produced.context.span_id


def test_redact_strips_span_links(wired: Callable[[], list[ReadableSpan]]) -> None:
    with telemetry.tracer().start_as_current_span("parent") as parent:
        parent_ctx = parent.get_span_context()
    link = trace.Link(parent_ctx, attributes={"request": SECRET})
    with telemetry.tracer().start_as_current_span("child", links=[link]):
        pass

    _, child = wired()
    assert child.links == ()
    assert SECRET not in _texts(child)


def test_publish_retry_creates_producer_span_with_traceparent(
    spans: InMemorySpanExporter,
) -> None:
    exchange = Exchange()
    publisher = amqp.AmqpQueuePublisher(
        cast(AbstractExchange, exchange), cast(AbstractExchange, exchange)
    )
    asyncio.run(publisher.publish_retry(pending(), "30s"))

    expected_queue = amqp.retry_queue("30s", "fast")
    [message] = exchange.published
    assert message.headers is not None
    assert str(message.headers["traceparent"]).startswith("00-")
    [exported] = spans.get_finished_spans()
    assert exported.name == f"{expected_queue} publish"
    assert exported.kind is SpanKind.PRODUCER
    assert (exported.attributes or {})["run_id"] == str(RUN)
    assert (exported.attributes or {})["messaging.destination.name"] == expected_queue


def test_revive_and_refresh_rules_passes_record_spans(spans: InMemorySpanExporter) -> None:
    class OkReviver:
        async def execute(self) -> int:
            return 2

    class FailReviver:
        async def execute(self) -> int:
            raise RuntimeError(SECRET)

    class OkRefresher:
        async def execute(self) -> int:
            return 1

    class FailRefresher:
        async def execute(self) -> int:
            raise RuntimeError(SECRET)

    assert asyncio.run(webhook_worker.revive_once(cast(Any, OkReviver()))) == 2
    assert asyncio.run(webhook_worker.revive_once(cast(Any, FailReviver()))) == 0
    assert asyncio.run(webhook_worker.refresh_rules_once(cast(Any, OkRefresher()))) == 1
    assert asyncio.run(webhook_worker.refresh_rules_once(cast(Any, FailRefresher()))) == 0

    revive_ok, revive_err, rules_ok, rules_err = spans.get_finished_spans()
    assert revive_ok.name == "webhook.revive"
    assert (revive_ok.attributes or {})["dmc.provider"] == "github"
    assert revive_ok.status.status_code is StatusCode.UNSET
    assert revive_err.name == "webhook.revive"
    assert (revive_err.attributes or {})["dmc.provider"] == "github"
    assert revive_err.status.status_code is StatusCode.ERROR
    assert (revive_err.attributes or {})["error.type"] == "RuntimeError"
    assert rules_ok.name == "rules.refresh"
    assert "dmc.provider" not in (rules_ok.attributes or {})
    assert rules_ok.status.status_code is StatusCode.UNSET
    assert rules_err.name == "rules.refresh"
    assert "dmc.provider" not in (rules_err.attributes or {})
    assert rules_err.status.status_code is StatusCode.ERROR
    assert (rules_err.attributes or {})["error.type"] == "RuntimeError"
    assert SECRET not in _texts(revive_err) + _texts(rules_err)


def test_job_span_marks_an_escaping_error(spans: InMemorySpanExporter) -> None:
    with (
        pytest.raises(RuntimeError),
        telemetry.job_span("webhook.replay", {"dmc.provider": "github"}),
    ):
        raise RuntimeError(SECRET)

    [exported] = spans.get_finished_spans()
    assert exported.status.status_code is StatusCode.ERROR
    assert (exported.attributes or {})["error.type"] == "RuntimeError"
    assert [event.name for event in exported.events] == ["exception"]
    assert (exported.events[0].attributes or {})["exception.type"] == "RuntimeError"
    assert SECRET not in _texts(exported)


def test_deadline_exceeded_in_handle_review_run_marks_span_and_logs_error_type(
    spans: InMemorySpanExporter, span_errors: None, caplog: pytest.LogCaptureFixture
) -> None:
    from tests.review_run_worker_fakes import Clock

    async def hanging(claimed: ClaimedAttempt) -> bool:
        await asyncio.Event().wait()
        return True

    async def deliver() -> None:
        with telemetry.consume_span("review.run", {}, RUN):
            await handler(
                FakeRun(),
                hanging,
                clock=Clock(step=timedelta(seconds=90)),
                heartbeat=timedelta(milliseconds=5),
            ).execute(RUN)

    with caplog.at_level(logging.ERROR):
        asyncio.run(deliver())

    [exported] = spans.get_finished_spans()
    assert exported.status.status_code is StatusCode.ERROR
    assert (exported.attributes or {})["error.type"] == "deadline_exceeded"
    assert exported.status.description == "deadline_exceeded"
    formatter = JsonFormatter("worker")
    entries = [
        json.loads(formatter.format(record))
        for record in caplog.records
        if "attempt failed" in record.getMessage()
    ]
    assert len(entries) == 1
    assert entries[0]["run_id"] == str(RUN)
    assert entries[0]["error_type"] == "deadline_exceeded"


def test_cancellation_signal_and_reconciler_failures_log_run_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from tests import test_publish_cancellation_signals as cancel_mod
    from tests import test_reconcile_runs as reconcile_mod

    cancel_uow = cancel_mod.Uow()
    cancel_uc = PublishCancellationSignals(
        uow_factory=lambda: cancel_uow,
        publisher=cancel_mod.Publisher(cancel_uow, fail=True),
        now=lambda: cancel_mod._NOW,
    )

    t17_id = UUID(int=17)
    t18_id = UUID(int=18)
    rec_store = reconcile_mod.Store(
        {
            t17_id: reconcile_mod.Run(
                t17_id, "publishing", 1, lease_until=reconcile_mod.NOW - timedelta(seconds=1)
            ),
            t18_id: reconcile_mod.Run(
                t18_id, "queued", 0, available_at=reconcile_mod.NOW - timedelta(minutes=11)
            ),
        }
    )

    class FailingPublisher:
        async def publish_confirmed(self, message: Any, *, kind: Any = None) -> None:
            raise RuntimeError("confirm failed")

        async def publish_review(self, pointer: ReviewPublishPointer) -> None:
            raise RuntimeError("review publish failed")

    with caplog.at_level(logging.ERROR):
        asyncio.run(cancel_uc.replay_pending())
        asyncio.run(
            ReconcileRuns(
                uow_factory=lambda: reconcile_mod.Uow(rec_store),
                run_publisher=FailingPublisher(),
                review_queue=FailingPublisher(),
                now=lambda: reconcile_mod.NOW,
            ).execute()
        )

    formatter = JsonFormatter("worker")
    entries = [json.loads(formatter.format(record)) for record in caplog.records]
    cancel_entry = next(e for e in entries if "Cancellation signal remains pending" in e["message"])
    t17_entry = next(e for e in entries if "T17 republication failed" in e["message"])
    t18_entry = next(e for e in entries if "Reconciler republication failed" in e["message"])
    assert cancel_entry["run_id"] == str(cancel_mod._RUN)
    assert cancel_entry["error_type"] == "RuntimeError"
    assert t17_entry["run_id"] == str(t17_id)
    assert t18_entry["run_id"] == str(t18_id)
