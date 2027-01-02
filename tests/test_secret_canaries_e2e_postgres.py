"""End-to-end 6-secret canary isolation suite on live PostgreSQL and RabbitMQ (#307 Ch.3).

Every case runs the full chain: signed ``POST /webhooks/github`` -> ``replay_pending`` ->
real RabbitMQ -> real ``run_worker`` -> fake LLM / fake GitHub -> ``GET /api/runs/{id}``.
All canary values are synthetic and RS256 keys are generated ephemerally at runtime
(``.gitleaks.toml``).

Opt-in: ``TEST_DATABASE_URL`` (disposable PostgreSQL) and ``TEST_RABBITMQ_URL`` (disposable
RabbitMQ: the review topology is deleted around every case); in CI ``RABBITMQ_URL``.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.bootstrap.portal_auth import get_auth_scope
from app.bootstrap.reviews_api import ReviewsApiResources, get_run_repository
from app.common.infrastructure.telemetry import JsonFormatter
from app.main import app
from app.modules.auth.application.scope import AuthScope
from app.modules.integrations.webhooks.infrastructure.github_installation_tree_provider import (
    StaticGitHubInstallationAccessTokenProvider,
)
from app.modules.reviews.application import publish_run_review as publish_run_review_mod
from app.modules.reviews.infrastructure.amqp import amqp_channels
from app.worker import WorkerSettings, run_worker
from tests.rules_md_e2e import (
    _WORKSPACE,
    APP_ID,
    PLAIN_RULES,
    REPO,
    WEBHOOK_SECRET,
    FakeGitHub,
    FakeLlm,
    Seed,
    Stack,
    _completed_check_run,
    _deliver,
    _github,
    _pull_request,
    _reset,
    _settled,
)
from tests.worker_queue_postgres import (
    _APP_PEM,
    LLM_ENV,
    SHORT_DELAYS,
    _reset_topology,
)

pytest_plugins = ("tests.rules_md_e2e",)
pytestmark = [pytest.mark.integration, pytest.mark.security]

INSTALLATION_TOKEN_CANARY = "ghs_t307_e2e_installation_canary"
LLM_KEY_CANARY = "FAKE_E2E_LLM_KEY_CANARY_307"
OAUTH_CLIENT_SECRET_CANARY = "FAKE_E2E_OAUTH_SECRET_CANARY_307"


def _pem_body_slice(pem: str) -> str:
    body = "".join(line for line in pem.splitlines() if not line.startswith("-----"))
    return body[120:168]


def _generate_jwt_private_key() -> str:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()


_APP_PEM_CHUNK = _pem_body_slice(_APP_PEM)
_JWT_PRIVATE_PEM = _generate_jwt_private_key()
_JWT_PRIVATE_CHUNK = _pem_body_slice(_JWT_PRIVATE_PEM)

ALL_CANARIES = (
    WEBHOOK_SECRET,
    _APP_PEM,
    _APP_PEM_CHUNK,
    INSTALLATION_TOKEN_CANARY,
    LLM_KEY_CANARY,
    OAUTH_CLIENT_SECRET_CANARY,
    _JWT_PRIVATE_PEM,
    _JWT_PRIVATE_CHUNK,
)


def _assert_no_canaries(**sinks: str) -> None:
    for sink_name, content in sinks.items():
        for canary in ALL_CANARIES:
            assert canary not in content, f"Canary leaked into {sink_name}"


class _CanaryGitHub(FakeGitHub):
    """FakeGitHub that mints ``INSTALLATION_TOKEN_CANARY`` and optionally injects faults."""

    def __init__(
        self,
        base: FakeGitHub,
        *,
        token_error_status: int | None = None,
        diff_error_status: int | None = None,
        publish_error_status: int | None = None,
    ) -> None:
        super().__init__(base.base, base.head, base.fault)
        self._token_error_status = token_error_status
        self._diff_error_status = diff_error_status
        self._publish_error_status = publish_error_status

    def _route(self, request: httpx.Request) -> httpx.Response | None:
        method, path = request.method, request.url.path
        if path == "/app/installations/17/access_tokens":
            if self._token_error_status is not None:
                return httpx.Response(
                    self._token_error_status,
                    json={"message": f"token exchange failed for {INSTALLATION_TOKEN_CANARY}"},
                    headers={
                        "X-Echo-Token": INSTALLATION_TOKEN_CANARY,
                        "WWW-Authenticate": f"Bearer {INSTALLATION_TOKEN_CANARY}",
                    },
                )
            return httpx.Response(
                201,
                json={"token": INSTALLATION_TOKEN_CANARY, "expires_at": "2099-01-01T00:00:00Z"},
            )
        if path == f"{REPO}/pulls/7/files" and self._diff_error_status is not None:
            token = request.headers.get("Authorization", "").removeprefix("Bearer ")
            return httpx.Response(
                self._diff_error_status,
                json={"message": f"diff fetch failed for {token}"},
                headers={
                    "X-Echo-Token": token,
                    "WWW-Authenticate": f"Bearer {token}",
                },
            )
        if (
            path == f"{REPO}/pulls/7/reviews"
            and method == "POST"
            and self._publish_error_status is not None
        ):
            token = request.headers.get("Authorization", "").removeprefix("Bearer ")
            return httpx.Response(
                self._publish_error_status,
                json={"message": f"publish failed for {token}"},
                headers={
                    "X-Echo-Token": token,
                    "WWW-Authenticate": f"Bearer {token}",
                },
            )
        return super()._route(request)


class _ErrorEchoLlm:
    """LLM endpoint returning HTTP status with ONLY its own Authorization key echoed."""

    def __init__(self, status_code: int) -> None:
        self._status_code = status_code

    def __call__(self, request: httpx.Request) -> httpx.Response:
        key = request.headers.get("Authorization", "").removeprefix("Bearer ")
        return httpx.Response(
            self._status_code,
            json={"error": {"code": "upstream_error", "message": f"rejected key {key}"}},
            headers={
                "X-Echo-Key": key,
                "WWW-Authenticate": f"Bearer {key}",
            },
        )


def _wire_env_and_short_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_CLIENT_SECRET", OAUTH_CLIENT_SECRET_CANARY)
    monkeypatch.setenv("AUTH_JWT_PRIVATE_KEY", _JWT_PRIVATE_PEM)
    monkeypatch.setattr(
        publish_run_review_mod,
        "PUBLISH_RETRY_PAUSES",
        (timedelta(milliseconds=10),) * 3,
    )


async def _execute_e2e_chain(
    stack: Stack,
    github: _CanaryGitHub,
    llm: Any,
    *,
    expect_check_run: bool,
) -> tuple[str, str, str, str, str, str]:
    """Run signed webhook -> replay -> RabbitMQ -> worker -> DB + GET /api/runs/{id}."""
    engine = create_async_engine(
        stack.database_url,
        connect_args={"options": f"-csearch_path={stack.schema}"},
        poolclass=NullPool,
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)
    client = httpx.AsyncClient(
        base_url="https://api.github.test", transport=httpx.MockTransport(github)
    )
    settings = WorkerSettings.from_environment(
        {
            "DATABASE_URL": f"{stack.database_url}?options=-csearch_path%3D{stack.schema}",
            "RABBITMQ_URL": stack.rabbitmq_url,
            "WORKER_ID": "secret-canary-e2e",
            "GITHUB_APP_ID": str(APP_ID),
            "GITHUB_APP_PRIVATE_KEY": _APP_PEM,
            "GITHUB_API_URL": "https://api.github.test",
            **(LLM_ENV | {"LLM_API_KEYS": LLM_KEY_CANARY}),
        }
    )
    try:
        resources = ReviewsApiResources(engine, factory)
        async with amqp_channels(stack.rabbitmq_url, SHORT_DELAYS) as channels:
            receiver = resources.github_delivery_receiver(
                client=client,
                token_provider=StaticGitHubInstallationAccessTokenProvider(
                    INSTALLATION_TOKEN_CANARY
                ),
                bot_login="reviewer[bot]",
                run_publisher=channels.publisher,
                app_id=APP_ID,
            )
            await _deliver(
                resources,
                {
                    "action": "labeled",
                    "number": 7,
                    "installation": {"id": 17},
                    "repository": {"id": 101, "full_name": "octo/repo"},
                    "sender": {"type": "User"},
                    "label": {"name": "ai-review"},
                    "pull_request": _pull_request(github.files),
                },
            )
            await receiver.replay_pending()
        async with factory() as session:
            runs = [
                tuple(row)
                for row in await session.execute(
                    text("SELECT id, state, trigger, message_published_at IS NOT NULL FROM runs")
                )
            ]
        assert [row[1:] for row in runs] == [("queued", "webhook", True)], runs
        run_id = runs[0][0]
        worker = asyncio.create_task(
            run_worker(
                settings,
                delays=SHORT_DELAYS,
                github_transport=httpx.MockTransport(github),
                llm_transport=httpx.MockTransport(llm),
            )
        )
        try:
            state, _attempt, _error_code = await _settled(factory, run_id, worker)
            if expect_check_run:
                await _completed_check_run(github)
        finally:
            worker.cancel()
            await asyncio.gather(worker, return_exceptions=True)

        async with factory() as session:
            error_message = await session.scalar(
                text("SELECT error_message FROM runs WHERE id = :id"),
                {"id": run_id},
            )
            action_rows = (
                await session.execute(
                    text("SELECT tool, request, response FROM run_actions WHERE run_id = :id"),
                    {"id": run_id},
                )
            ).all()
        actions = [tuple(row) for row in action_rows]

        scope = AuthScope(user_id=42, workspace_ids=(_WORKSPACE,))
        overrides = app.dependency_overrides.copy()
        app.dependency_overrides[get_auth_scope] = lambda: scope
        app.dependency_overrides[get_run_repository] = lambda: resources.run_repository(
            allow_unscoped=True
        )
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://test"
            ) as api_client:
                api_resp = await api_client.get(f"/api/runs/{run_id}")
        finally:
            app.dependency_overrides.clear()
            app.dependency_overrides.update(overrides)
        assert api_resp.status_code == 200, api_resp.text
        api_text = f"{api_resp.text}\n{dict(api_resp.headers)!r}"
        return (
            state,
            json.dumps(actions, default=str),
            error_message or "",
            api_text,
            json.dumps(github.check_runs),
            json.dumps(github.reviews),
        )
    finally:
        await client.aclose()
        await engine.dispose()


def _run_case(
    stack: Stack,
    caplog: pytest.LogCaptureFixture,
    github: _CanaryGitHub,
    llm: Any,
    *,
    expect_check_run: bool = True,
) -> tuple[str, list[dict[str, Any]]]:
    _reset(stack, Seed.V4)
    try:
        with caplog.at_level(logging.DEBUG):
            (
                state,
                run_actions_json,
                error_message,
                api_run_text,
                check_runs_json,
                reviews_json,
            ) = asyncio.run(
                _execute_e2e_chain(stack, github, llm, expect_check_run=expect_check_run)
            )
    finally:
        asyncio.run(_reset_topology(stack.rabbitmq_url))

    formatter = JsonFormatter("worker")
    logs = "\n".join(
        [
            caplog.text,
            *(repr(vars(record)) for record in caplog.records),
            *(formatter.format(record) for record in caplog.records),
        ]
    )
    _assert_no_canaries(
        logs=logs,
        run_actions=run_actions_json,
        error_message=error_message,
        api_run=api_run_text,
        check_runs=check_runs_json,
        reviews=reviews_json,
    )
    return state, github.reviews


def test_e2e_happy_path_keeps_all_six_secret_canaries_out_of_all_sinks(
    stack: Stack,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All 6 secrets wired into a real succeeded run never reach logs, DB, API, or GitHub."""
    _wire_env_and_short_retries(monkeypatch)
    github = _CanaryGitHub(_github(PLAIN_RULES))
    state, reviews = _run_case(stack, caplog, github, FakeLlm())
    assert state == "succeeded"
    assert len(reviews) == 1


@pytest.mark.parametrize("status_code", [401, 403, 429, 500])
def test_e2e_llm_error_keeps_all_six_secret_canaries_out_of_all_sinks(
    stack: Stack,
    status_code: int,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LLM 401/403/429/500 echoing its own key never leaks any of the 6 secret canaries."""
    _wire_env_and_short_retries(monkeypatch)
    github = _CanaryGitHub(_github(PLAIN_RULES))
    state, _ = _run_case(stack, caplog, github, _ErrorEchoLlm(status_code))
    assert state == "failed"


@pytest.mark.parametrize("status_code", [401, 403, 429, 500])
def test_e2e_token_exchange_error_keeps_all_six_secret_canaries_out_of_all_sinks(
    stack: Stack,
    status_code: int,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Token-exchange 401/403/429/500 echoing installation token never leaks any secret canary."""
    _wire_env_and_short_retries(monkeypatch)
    github = _CanaryGitHub(_github(PLAIN_RULES), token_error_status=status_code)
    state, _ = _run_case(stack, caplog, github, FakeLlm(), expect_check_run=False)
    assert state == "failed"


@pytest.mark.parametrize("status_code", [401, 403, 429, 500])
def test_e2e_diff_fetch_error_keeps_all_six_secret_canaries_out_of_all_sinks(
    stack: Stack,
    status_code: int,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Diff-fetch 401/403/429/500 echoing installation token never leaks any secret canary."""
    _wire_env_and_short_retries(monkeypatch)
    github = _CanaryGitHub(_github(PLAIN_RULES), diff_error_status=status_code)
    state, _ = _run_case(stack, caplog, github, FakeLlm())
    assert state == "failed"


@pytest.mark.xfail(
    strict=True,
    reason=(
        "#729: github_review_publication._publish_error stores unredacted GitHub error body "
        "in run_actions and runs.error_message"
    ),
)
@pytest.mark.parametrize("status_code", [401, 403, 429, 500])
def test_e2e_publish_error_keeps_all_six_secret_canaries_out_of_all_sinks(
    stack: Stack,
    status_code: int,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Publish 401/403/429/500 echoing installation token must not leak into DB/logs/API."""
    _wire_env_and_short_retries(monkeypatch)
    github = _CanaryGitHub(_github(PLAIN_RULES), publish_error_status=status_code)
    state, _ = _run_case(stack, caplog, github, FakeLlm())
    assert state == "failed"
