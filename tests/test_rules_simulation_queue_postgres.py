"""A rules simulation from ``POST`` through RabbitMQ and the real worker to ``GET`` (#311 Part 4).

Opt-in: ``TEST_DATABASE_URL`` and ``TEST_RABBITMQ_URL`` (disposable: the tests delete and
redeclare the review topology). ``run_worker`` itself runs; only the model provider is an
``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable, Coroutine, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import Any

import httpx
import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.common.infrastructure.telemetry import JsonFormatter
from app.modules.auth.application.scope import AuthScope
from app.modules.reviews.application.prompt_builder import DEFAULT_BACKEND_V1_CHECKSUM
from app.modules.reviews.application.run_failures import RetryDelays
from app.modules.reviews.infrastructure.amqp import (
    DEAD_LETTER_QUEUE,
    SIMULATION_QUEUE,
    amqp_channels,
)
from app.worker import WorkerSettings, run_worker
from tests.llm_fakes import completion
from tests.portal_postgres import REPO_A, WS_A, Env, api, portal_schema
from tests.rules_simulation_fakes import PASTED_PATH, FakeSimulationModels, pasted_finding
from tests.rules_simulation_postgres import (
    run_rows,
    run_scenario,
    seed_stand,
    store_failed_simulations,
    usage_rows,
)
from tests.worker_queue_postgres import LLM_ENV

pytest_plugins = ("tests.telemetry_fakes",)

pytestmark = pytest.mark.integration

_ALICE = AuthScope(42, (WS_A,))
_CODE_SECRET = "sk_sandbox_CODE_4f1c"
_RULES_SECRET = "sk_sandbox_RULES_77aa"
_POSTED = {
    "mode": "code",
    "path": PASTED_PATH,
    "content": f"import os\nkey = '{_CODE_SECRET}'\nprint(os.environ)\n",
    "rulesMd": f"Never print secrets such as {_RULES_SECRET}.\n",
}
_FINISHED = ("succeeded", "failed")

type Provider = (
    Callable[[httpx.Request], httpx.Response]
    | Callable[[httpx.Request], Coroutine[None, None, httpx.Response]]
)


@pytest.fixture
def env() -> Iterator[Env]:
    database_url = os.environ.get("TEST_DATABASE_URL")
    rabbitmq_url = os.environ.get("TEST_RABBITMQ_URL") or (
        os.environ.get("RABBITMQ_URL") if os.environ.get("GITHUB_ACTIONS") == "true" else None
    )
    if database_url is None or rabbitmq_url is None:
        pytest.skip("set TEST_DATABASE_URL and TEST_RABBITMQ_URL to run simulation queue tests")
    with portal_schema(database_url, rabbitmq_url) as schema:
        run_scenario(schema, seed_stand)
        yield schema


async def _rows(factory: async_sessionmaker[Any], columns: str) -> list[tuple[Any, ...]]:
    async with factory() as session:
        rows = await session.execute(text(f"SELECT {columns} FROM rules_simulations"))
        return [tuple(row) for row in rows]


async def _waiting(env: Env, queue: str) -> int:
    assert env.rabbitmq_url is not None
    async with amqp_channels(env.rabbitmq_url, RetryDelays()) as channels:
        declared = await (await channels.consumer_queue(queue)).declare()
        assert declared.message_count is not None
        return declared.message_count


def _work(env: Env, provider: Provider, until: Callable[[], Awaitable[bool]] | None = None) -> None:
    """Run the worker until every simulation is finished, or until ``until``; then cancel it."""

    async def scenario(factory: async_sessionmaker[Any]) -> None:
        async def finished() -> bool:
            rows = await _rows(factory, "status::text")
            return all(status in _FINISHED for (status,) in rows)

        settings = WorkerSettings.from_environment(
            {
                "DATABASE_URL": f"{env.database_url}?options=-csearch_path%3D{env.schema}",
                "RABBITMQ_URL": env.rabbitmq_url or "",
                "WORKER_ID": "simulations",
                **LLM_ENV,
            }
        )
        worker = asyncio.create_task(
            run_worker(settings, llm_transport=httpx.MockTransport(provider))
        )
        try:
            async with asyncio.timeout(30):
                while not await (until or finished)():
                    assert not worker.done(), worker.exception()
                    await asyncio.sleep(0.05)
                # The ack follows the last commit.
                await asyncio.sleep(0.3)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

    run_scenario(env, scenario)


def test_a_posted_simulation_reaches_succeeded_through_the_queue(env: Env) -> None:
    models = FakeSimulationModels(
        [pasted_finding(3, start_line=2, rule_name=".review/rules.md"), pasted_finding(1)]
    )
    before: list[tuple[int, ...]] = []

    async def count_runs(factory: async_sessionmaker[Any]) -> None:
        before.append(await run_rows(factory))

    run_scenario(env, count_runs)
    with api(env, _ALICE) as (client, _):
        created = client.post(f"/api/repos/{REPO_A}/rules-simulations", json=_POSTED)
        # The worker starts after the message was sent: the API declared the queue.
        _work(env, models.handle)
        body = client.get(f"/api/rules-simulations/{created.json()['id']}").json()

    assert (created.status_code, created.json()["status"]) == (202, "queued")
    assert (body["status"], body["errorCode"], body["stopReason"]) == ("succeeded", None, None)
    assert [
        (finding["path"], finding["startLine"], finding["line"], finding["ruleName"])
        for finding in body["findings"]
    ] == [(PASTED_PATH, 2, 3, ".review/rules.md"), (PASTED_PATH, None, 1, None)]
    # A review and a verification of 10 tokens in ($1/M) and 5 out ($2/M) each.
    assert (body["tokensIn"], body["tokensOut"], body["costUsd"]) == (20, 10, 0.00004)
    run_scenario(env, count_runs)
    assert before[0] == before[1], "a simulation created rows of a run"
    assert asyncio.run(_waiting(env, SIMULATION_QUEUE)) == 0
    assert asyncio.run(_waiting(env, DEAD_LETTER_QUEUE)) == 0


def test_the_11th_simulation_within_an_hour_reaches_no_model_and_costs_nothing(env: Env) -> None:
    models = FakeSimulationModels([pasted_finding(1)])
    spent: list[list[tuple[Any, ...]]] = []

    async def store_nine(factory: async_sessionmaker[Any]) -> None:
        now = datetime.now(UTC)
        await store_failed_simulations(factory, [now - timedelta(minutes=m) for m in range(1, 10)])

    async def read_usage(factory: async_sessionmaker[Any]) -> None:
        spent.append(await usage_rows(factory))
        assert len(await _rows(factory, "id")) == 10

    run_scenario(env, store_nine)
    with api(env, _ALICE) as (client, _):
        tenth = client.post(f"/api/repos/{REPO_A}/rules-simulations", json=_POSTED)
        _work(env, models.handle)
        run_scenario(env, read_usage)
        refused = client.post(f"/api/repos/{REPO_A}/rules-simulations", json=_POSTED)

    assert tenth.status_code == 202
    assert (refused.status_code, refused.json()) == (429, {"detail": "simulation_rate_limited"})
    # The oldest of the nine leaves the window about 51 minutes from now.
    assert 50 * 60 < int(refused.headers["Retry-After"]) <= 51 * 60
    assert asyncio.run(_waiting(env, SIMULATION_QUEUE)) == 0
    run_scenario(env, read_usage)
    # The review and the verification of the 10th, and nothing after them.
    assert len(models.urls) == len(spent[0]) == 2
    assert spent[0] == spent[1]


def _refusing_verifier(models: FakeSimulationModels) -> Provider:
    """The review is paid; then the provider refuses and quotes what it was sent."""

    def provider(request: httpx.Request) -> httpx.Response:
        name = json.loads(request.content)["response_format"]["json_schema"]["name"]
        if name == "VerificationOutput":
            return httpx.Response(400, json={"error": {"message": request.content.decode()}})
        return models.handle(request)

    return provider


def _quoting_answer(_: FakeSimulationModels) -> Provider:
    """Every answer is paid and is not a review."""
    return lambda request: completion(f"The code holds {_CODE_SECRET}, not {_RULES_SECRET}.")


def _quoting_ids(models: FakeSimulationModels) -> Provider:
    """A paid review and verifier answers whose ids are text of the paste and of the rules."""

    def provider(request: httpx.Request) -> httpx.Response:
        answer = models.handle(request).json()["choices"][0]["message"]["content"]
        verified = json.loads(answer)
        for decision in verified.get("decisions", []):
            decision["evidence_refs"][0]["block_id"] = _CODE_SECRET
            decision["requirement_refs"] = [
                {"block_id": _RULES_SECRET, "check_id": None, "start_line": 1, "end_line": 1}
            ]
        return completion(json.dumps(verified))

    return provider


def _quoting_rule(_: FakeSimulationModels) -> Provider:
    """Review answers whose ``rule_name`` is text of the rules: the whole answer is refused."""
    return FakeSimulationModels([pasted_finding(3, rule_name=_RULES_SECRET)]).handle


def _raising_client(_: FakeSimulationModels) -> Provider:
    """An error the gateway does not know, whose text is the request."""

    def provider(request: httpx.Request) -> httpx.Response:
        raise RuntimeError(request.content.decode())

    return provider


def _context_overflow_413(_: FakeSimulationModels) -> Provider:
    """HTTP 413 echoing both pasted code and rules in the provider error body."""

    def provider(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            413,
            json={"error": {"message": f"too long: {_CODE_SECRET} {_RULES_SECRET}"}},
        )

    return provider


@dataclass
class Playground:
    """One simulation of ``_POSTED`` and everything it leaves behind in the worker and the API."""

    env: Env
    caplog: pytest.LogCaptureFixture
    spans: InMemorySpanExporter

    def simulate(self, provider: Provider) -> dict[str, Any]:
        """The answer of ``GET`` once the worker is done; neither secret may be anywhere."""
        with self.caplog.at_level(logging.DEBUG), api(self.env, _ALICE) as (client, _):
            created = client.post(f"/api/repos/{REPO_A}/rules-simulations", json=_POSTED)
            _work(self.env, provider)
            read = client.get(f"/api/rules-simulations/{created.json()['id']}")
        exported = self.spans.get_finished_spans()
        assert "review.simulation" in {span.name for span in exported}
        in_production = JsonFormatter("worker")
        for where, seen in {
            "answer": read.text,
            "row": self._stored_row(),
            "development log": self.caplog.text,
            "log records": "\n".join(map(in_production.format, self.caplog.records)),
            "spans": "\n".join(span.to_json() for span in exported),
        }.items():
            assert seen, where
            assert _CODE_SECRET not in seen, where
            assert _RULES_SECRET not in seen, where
        body: dict[str, Any] = read.json()
        return body

    def _stored_row(self) -> str:
        stored: list[Any] = []

        async def read_row(factory: async_sessionmaker[Any]) -> None:
            columns = "to_jsonb(rules_simulations) - 'content' - 'rules_md'"
            stored.extend(await _rows(factory, columns))

        run_scenario(self.env, read_row)
        return repr(stored)


@pytest.fixture
def playground(
    env: Env, caplog: pytest.LogCaptureFixture, spans: InMemorySpanExporter
) -> Playground:
    return Playground(env, caplog, spans)


@pytest.mark.parametrize(
    ("provider", "code", "cost"),
    [
        (_refusing_verifier, "verification_unavailable", 0.00002),
        (_quoting_answer, "llm_invalid_output", 0.00004),
        (_quoting_rule, "llm_invalid_output", 0.00004),
        (_quoting_ids, "verification_invalid_output", 0.00006),
        (_raising_client, "internal_error", 0.0),
        (_context_overflow_413, "llm_context_overflow", 0.0),
    ],
    ids=[
        "refused-verification",
        "unusable-answers",
        "quoting-rule",
        "quoting-ids",
        "raising-client",
        "context-overflow-413",
    ],
)
def test_a_failed_simulation_keeps_its_cost_and_leaks_neither_code_nor_rules(
    playground: Playground,
    provider: Callable[[FakeSimulationModels], Provider],
    code: str,
    cost: float,
) -> None:
    body = playground.simulate(provider(FakeSimulationModels([pasted_finding(3)])))

    assert (body["status"], body["errorCode"]) == ("failed", code)
    assert (body["findings"], body["context"]) == (None, None)
    assert body["costUsd"] == cost


def test_a_review_that_quotes_the_paste_in_its_ids_leaks_nothing(playground: Playground) -> None:
    shown = pasted_finding(1)
    [evidence] = shown["evidence_refs"]
    models = FakeSimulationModels(
        [
            shown,
            pasted_finding(2, path=_CODE_SECRET),
            {**pasted_finding(2), "evidence_refs": [{**evidence, "block_id": _CODE_SECRET}]},
        ]
    )

    body = playground.simulate(models.handle)

    assert body["status"] == "succeeded"
    assert [(item["path"], item["line"]) for item in body["findings"]] == [(PASTED_PATH, 1)]


def test_the_answer_says_what_a_finding_rests_on_and_what_the_model_was_given(
    playground: Playground,
) -> None:
    models = FakeSimulationModels(
        [pasted_finding(3, rule_name=".review/rules.md"), pasted_finding(1)]
    )

    body = playground.simulate(models.handle)

    assert [
        (finding["verification"], finding["requirementRefs"]) for finding in body["findings"]
    ] == [("supported", [{"startLine": 1, "endLine": 1, "checkId": None}]), ("supported", [])]
    context = body["context"]
    # Far more than the 10 tokens of the usage: the size of the prompt, by the service's count.
    assert context.pop("tokens") > 1000
    assert context == {
        "path": PASTED_PATH,
        "language": "Python",
        "rules": [
            {
                "source": ".review/rules.md",
                "checksum": sha256(_POSTED["rulesMd"].encode()).hexdigest(),
            },
            {"source": "service-defaults", "checksum": DEFAULT_BACKEND_V1_CHECKSUM},
        ],
        "symbols": ["key"],
        "imports": ["os"],
    }


def test_a_stopped_worker_frees_the_user_and_the_message_pays_for_nothing_again(env: Env) -> None:
    calls = 0

    async def hanging(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def asked() -> bool:
        return calls > 0

    async def drained() -> bool:
        return await _waiting(env, SIMULATION_QUEUE) == 0

    with api(env, _ALICE) as (client, _):
        created = client.post(f"/api/repos/{REPO_A}/rules-simulations", json=_POSTED)
        _work(env, hanging, until=asked)
        body = client.get(f"/api/rules-simulations/{created.json()['id']}").json()
        left = asyncio.run(_waiting(env, SIMULATION_QUEUE))
        _work(env, hanging, until=drained)
        again = client.post(f"/api/repos/{REPO_A}/rules-simulations", json=_POSTED)

    assert (body["status"], body["errorCode"]) == ("failed", "internal_error")
    assert left == 1, "an interrupted delivery must return to the queue"
    assert calls == 1
    assert again.status_code == 202
