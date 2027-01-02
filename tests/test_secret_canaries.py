"""Secret isolation canaries across webhooks, auth, LLM, VCS, publication, and logs (#307 Ch.3).

All canary values are unmistakably synthetic (``FAKE_*`` or short ``ghs_t307_*`` markers) and
RS256 private keys are generated ephemerally at runtime so no real credential or PEM material is
ever committed (``.gitleaks.toml``).

Existing LLM key rotation and installation-token cache canaries live in
``tests/test_llm_gateway.py::test_keys_never_reach_logs_exceptions_or_the_trace``,
``tests/test_github_webhook_delivery.py``, and ``tests/test_redis_installation_token_cache.py``.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import TracebackType
from typing import Any
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)
from fastapi.testclient import TestClient

from app.bootstrap import auth_api
from app.bootstrap.reviews_api import get_github_webhook_receipt_uow_factory
from app.common.domain.run_enums import Engine, RunStatus
from app.common.infrastructure.telemetry import JsonFormatter, configure_logging
from app.main import app, get_github_webhook_secret, to_run_detail_dto
from app.modules.auth.application.exchange_github_code import (
    AuthenticatedUser,
    ExchangeGitHubCode,
    GitHubProviderUnavailable,
)
from app.modules.auth.infrastructure.github_oauth import HttpGitHubOAuthClient
from app.modules.auth.infrastructure.jwt_tokens import (
    Rs256AccessTokenIssuer,
    Rs256AccessTokenVerifier,
)
from app.modules.integrations.webhooks.application.installation_access_token import (
    InstallationAccessTokenError,
)
from app.modules.integrations.webhooks.infrastructure.github_installation_tree_provider import (
    GitHubAppInstallationAccessTokenProvider,
    InMemoryInstallationAccessTokenCache,
    StaticGitHubInstallationAccessTokenProvider,
    TokenErrorClassifyingProvider,
)
from app.modules.reviews.application.check_runs import (
    CheckRunReport,
    CheckRunTarget,
    check_run_view,
)
from app.modules.reviews.application.get_run import (
    FindingView,
    GetRunDetail,
    RunDetail,
    RunReview,
)
from app.modules.reviews.application.get_run_comments import PublishedComment
from app.modules.reviews.application.list_runs import RunListItem, RunUsage
from app.modules.reviews.application.llm import LlmCallFailed, RunCallContext
from app.modules.reviews.application.policy_errors import policy_diagnostic_from_run
from app.modules.reviews.application.pr_description_badge import (
    InsertPrDescriptionBadge,
    PrDescriptionBadgeTarget,
)
from app.modules.reviews.application.prompt_builder import (
    ChangedFile,
    DiffLine,
    PromptBuilder,
    PullRequestMeta,
    RepoConventions,
    ReviewContext,
)
from app.modules.reviews.application.publish_run_review import (
    PublishError,
    PublishRunReview,
    ReviewSubmission,
)
from app.modules.reviews.application.run_failures import RunFailure
from app.modules.reviews.application.vcs_diff import PullRequestLocator
from app.modules.reviews.infrastructure.github_pr_body import GitHubPullRequestBody
from app.modules.reviews.infrastructure.github_review_publication import (
    GitHubCheckRunGateway,
    GitHubPullRequestReviewGateway,
)
from app.modules.reviews.infrastructure.github_vcs import HttpGitHubVcsProvider
from app.modules.reviews.infrastructure.llm.gateway import LlmGateway
from app.modules.reviews.infrastructure.llm.memory import (
    InMemoryLlmCallTrace,
    InMemoryUsageLedger,
)
from app.modules.reviews.infrastructure.llm.models import GatewayReviewModel
from app.modules.reviews.infrastructure.llm.settings import LlmSettings
from app.modules.reviews.infrastructure.llm.transport import OpenAICompatibleTransport
from app.modules.reviews.infrastructure.vcs_failures import classify_vcs_error, plain_error_body
from tests.github_webhook_fakes import FakeReceiptUnitOfWork
from tests.installation_onboarding_fakes import provider_checkpoint
from tests.llm_fakes import context_checkpoint
from tests.llm_gateway_fakes import FALLBACK, PRIMARY, completion
from tests.publish_run_review_fakes import (
    FINDING,
    HEAD,
    NOW,
    POINTER,
    RUN,
    Store,
    Trace,
    Uow,
    context,
)
from tests.review_run_worker_fakes import RUN as WORKER_RUN
from tests.review_run_worker_fakes import FakeRun, handler

pytestmark = pytest.mark.security

# Synthetic, unmistakable canaries compatible with .gitleaks.toml.
WEBHOOK_SECRET_CANARY = "FAKE_WEBHOOK_SECRET_CANARY_307"
INSTALLATION_TOKEN_CANARY = "ghs_t307_installation_canary"
LLM_KEY_CANARY = "FAKE_LLM_API_KEY_CANARY_307"
OAUTH_CLIENT_SECRET_CANARY = "FAKE_OAUTH_CLIENT_SECRET_CANARY_307"
DIFF_SECRET_LINE_CANARY = "FAKE_CLIENT_DIFF_SECRET_CANARY_307"

_WORKSPACE_ID = UUID("00000000-0000-0000-0000-000000003302")
_PROMPT_VERSION_ID = UUID("00000000-0000-0000-0000-000000003303")
_RULE_VERSION_ID = UUID("00000000-0000-0000-0000-000000003304")
_PR_META = PullRequestMeta(
    "Add token config", None, "dev", "feat/canary", "main", (), 1, 1, 0, False, False
)


class _StepClock:
    def __init__(self) -> None:
        self._now = NOW
        self._mono = 0.0

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        return self._mono

    async def sleep(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)
        self._mono += seconds


class _NoMeta:
    async def get_pull_request_meta(self, run_id: UUID) -> PullRequestMeta | None:
        del run_id
        return None


def _ephemeral_rsa_keys() -> tuple[str, str, str]:
    """Generate a runtime RS256 keypair and return (private_pem, public_pem, private_body_slice)."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()).decode()
    public_pem = (
        key.public_key().public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo).decode()
    )
    body_lines = [line for line in private_pem.splitlines() if not line.startswith("-----")]
    body = "".join(body_lines)
    # Middle chunk unique to the private key body (absent from public key and JWT signatures).
    return private_pem, public_pem, body[120:168]


def _all_log_text(caplog: pytest.LogCaptureFixture) -> str:
    """Include both formatted log output and raw record attributes (e.g. ``extra=``)."""
    return "\n".join([caplog.text, *(repr(vars(record)) for record in caplog.records)])


def _assert_no_canaries(canaries: tuple[str, ...], **sinks: str) -> None:
    for sink_name, content in sinks.items():
        for canary in canaries:
            assert canary not in content, f"Canary leaked into {sink_name}"


def _review_context(diff_line: str) -> ReviewContext:
    return ReviewContext(
        system="Pinned review system prompt.",
        rules=(),
        agents_md=None,
        conventions=RepoConventions(("Use env vars.",), ("Never hardcode secrets.",)),
        pr_meta=_PR_META,
        changed_files=(
            ChangedFile(
                "src/app.py",
                "modified",
                (DiffLine(3, "added", diff_line),),
            ),
        ),
        omitted_files=(),
    )


def _run_llm_gateway_call(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    review_ctx: ReviewContext,
    api_key: str,
    expect_failure: bool,
) -> tuple[LlmCallFailed | None, InMemoryLlmCallTrace]:
    clock = _StepClock()
    trace = InMemoryLlmCallTrace()
    ledger = InMemoryUsageLedger()
    settings = LlmSettings(
        primary=replace(PRIMARY, api_keys=(api_key,)),
        fallback=replace(FALLBACK, api_keys=(api_key,)),
    )
    run_ctx = RunCallContext(
        run_id=RUN,
        workspace_id=_WORKSPACE_ID,
        attempt=1,
        engine="fast",
        deadline=NOW + timedelta(seconds=600),
        prompt_version_id=_PROMPT_VERSION_ID,
        rule_version_id=_RULE_VERSION_ID,
    )

    async def invoke() -> LlmCallFailed | None:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            gateway = LlmGateway(
                settings,
                OpenAICompatibleTransport(client),
                ledger,
                trace,
                checkpoint=context_checkpoint,
                clock=clock,
                sleep=clock.sleep,
                jitter=lambda: 0.25,
                monotonic=clock.monotonic,
            )
            model = GatewayReviewModel(gateway, run_ctx, _NoMeta())
            if expect_failure:
                with pytest.raises(LlmCallFailed) as caught:
                    await model.draft_review(context=review_ctx)
                return caught.value
            await model.draft_review(context=review_ctx)
            return None

    return asyncio.run(invoke()), trace


def _run_detail_json(
    *,
    status: RunStatus,
    error_code: str | None,
    error_message: str | None,
    findings: list[FindingView] | None = None,
    summary: dict[str, str] | None = None,
) -> str:
    """Render the exact JSON payload returned by ``GET /api/runs/{id}``."""
    item = RunListItem(
        id=RUN,
        status=status,
        engine=Engine.FAST,
        attempt=1,
        cancel_requested=False,
        started_at=NOW,
        finished_at=NOW,
        error_code=error_code,
        model="primary-model",
        action_count=1,
        repo="octo/repo",
        number=7,
        title="Test PR",
        url="https://github.com/octo/repo/pull/7",
        head_sha=HEAD,
        created_at=NOW,
        trigger="webhook",
        summary_only=False,
        provider="github",
        usage=RunUsage(tokens_in=100, tokens_out=40, cost_usd=Decimal("0.001")),
        triggered_by="octocat",
        data_purged=False,
        policy_diagnostic=policy_diagnostic_from_run(
            status=status,
            error_code=error_code,
            error_message=error_message,
            provider="github",
            trace_diagnostic=None,
        ),
    )
    review = RunReview(
        author="octocat",
        head_ref="feat/canary",
        base_ref="main",
        findings=findings or [],
        summary=summary,
        usage_calls=1,
        saved_result=None,
    )

    class _DetailRepo:
        async def get_run(self, run_id: UUID) -> RunListItem | None:
            return item if run_id == RUN else None

        async def get_run_review(self, run_id: UUID) -> RunReview | None:
            return review if run_id == RUN else None

    detail: RunDetail | None = asyncio.run(GetRunDetail(_DetailRepo()).execute(RUN))
    assert detail is not None
    return to_run_detail_dto(detail).model_dump_json(by_alias=True)


def _check_run_text(
    *,
    state: str,
    error_code: str | None,
    saved_summary: dict[str, str] | None = None,
) -> str:
    view = check_run_view(
        CheckRunReport(
            target=CheckRunTarget(17, "octo/repo", HEAD, RUN),
            state=state,
            attempt=1,
            error_code=error_code,
            verdict="blocking" if state == "succeeded" else None,
            inline_count=1 if state == "succeeded" else 0,
            body_count=0,
            saved_summary=saved_summary,
        )
    )
    return json.dumps(
        {
            "status": view.status,
            "conclusion": view.conclusion,
            "title": view.title,
            "summary": view.summary,
        }
    )


@dataclass
class _CapturingStore(Store):
    """Store fake that also records ``runs.error_message`` written by ``finish()``."""

    error_message: str | None = None

    async def finish(
        self,
        run_id: UUID,
        *,
        from_state: str,
        worker_id: str | None,
        state: str,
        error_code: str | None,
        error_message: str | None,
        now: datetime,
        expected_publication: Any = None,
    ) -> bool:
        self.error_message = error_message
        return await super().finish(
            run_id,
            from_state=from_state,
            worker_id=worker_id,
            state=state,
            error_code=error_code,
            error_message=error_message,
            now=now,
            expected_publication=expected_publication,
        )


class _FakeAuthProfile:
    async def get_user(self, access_token: str) -> AuthenticatedUser:
        del access_token
        return AuthenticatedUser(42, "octocat", "Octo Cat", "https://github.test/avatar.png")


class _FakeAuthLinker:
    async def execute(
        self, access_token: str, *, expected_user_id: int | None = None
    ) -> tuple[UUID, ...]:
        del access_token, expected_user_id
        return (uuid4(),)


class _FakeAuthSessions:
    async def create(
        self, user: AuthenticatedUser, token_hash: str, family_id: UUID, expires_at: datetime
    ) -> None:
        del user, token_hash, family_id, expires_at


class _FakeAuthUow:
    def __init__(self) -> None:
        self.sessions = _FakeAuthSessions()

    async def __aenter__(self) -> _FakeAuthUow:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


# ---------------------------------------------------------------------------
# 1. Webhook HMAC secret canary
# ---------------------------------------------------------------------------


def test_webhook_secret_canary_never_leaks_to_logs_responses_or_receipts(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Webhook signing secret stays out of DEBUG logs, HTTP responses, and saved receipts."""
    receipts = FakeReceiptUnitOfWork()
    valid_body = json.dumps({"action": "added", "installation": {"id": 17}}).encode()
    valid_sig = (
        "sha256=" + hmac.new(WEBHOOK_SECRET_CANARY.encode(), valid_body, hashlib.sha256).hexdigest()
    )
    malformed_body = b"{not-json"
    malformed_sig = (
        "sha256="
        + hmac.new(WEBHOOK_SECRET_CANARY.encode(), malformed_body, hashlib.sha256).hexdigest()
    )

    app.dependency_overrides[get_github_webhook_secret] = lambda: WEBHOOK_SECRET_CANARY
    app.dependency_overrides[get_github_webhook_receipt_uow_factory] = lambda: lambda: receipts
    try:
        with caplog.at_level(logging.DEBUG):
            client = TestClient(app)
            ok_resp = client.post(
                "/webhooks/github",
                content=valid_body,
                headers={
                    "X-GitHub-Event": "installation_repositories",
                    "X-GitHub-Delivery": "canary-ok-1",
                    "X-Hub-Signature-256": valid_sig,
                    "Content-Type": "application/json",
                },
            )
            bad_sig_resp = client.post(
                "/webhooks/github",
                content=valid_body,
                headers={
                    "X-GitHub-Event": "installation_repositories",
                    "X-GitHub-Delivery": "canary-bad-sig",
                    "X-Hub-Signature-256": "sha256=" + "0" * 64,
                    "Content-Type": "application/json",
                },
            )
            bad_json_resp = client.post(
                "/webhooks/github",
                content=malformed_body,
                headers={
                    "X-GitHub-Event": "installation_repositories",
                    "X-GitHub-Delivery": "canary-bad-json",
                    "X-Hub-Signature-256": malformed_sig,
                    "Content-Type": "application/json",
                },
            )
    finally:
        app.dependency_overrides.clear()

    assert ok_resp.status_code == 202
    assert bad_sig_resp.status_code == 401
    assert bad_json_resp.status_code == 400

    captured = capsys.readouterr()
    _assert_no_canaries(
        (WEBHOOK_SECRET_CANARY,),
        logs=_all_log_text(caplog),
        stdout=captured.out,
        stderr=captured.err,
        responses=f"{ok_resp.text}\n{ok_resp.headers}\n{bad_sig_resp.text}\n{bad_json_resp.text}",
        receipts=repr(receipts.rows),
    )


# ---------------------------------------------------------------------------
# 2. GitHub App private key + installation token exchange canaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [201, 401, 403, 429, 500])
def test_github_app_private_key_and_installation_token_canaries_stay_out_of_logs_and_errors(
    status_code: int,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """GitHub App RSA key and installation token never leak on 201 or 401/403/429/500."""
    private_pem, _, private_chunk = _ephemeral_rsa_keys()
    canaries = (private_pem, private_chunk, INSTALLATION_TOKEN_CANARY)

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        if status_code == 201:
            expires_at = (datetime.now(UTC) + timedelta(hours=1)).isoformat().replace("+00:00", "Z")
            return httpx.Response(
                201,
                json={"token": INSTALLATION_TOKEN_CANARY, "expires_at": expires_at},
            )
        return httpx.Response(
            status_code,
            json={
                "message": f"Denied {INSTALLATION_TOKEN_CANARY} and {private_chunk}",
            },
            headers={
                "X-Echo-Token": INSTALLATION_TOKEN_CANARY,
                "WWW-Authenticate": f"Bearer {private_chunk}",
            },
        )

    async def scenario() -> str:
        async with httpx.AsyncClient(
            base_url="https://api.github.test",
            transport=httpx.MockTransport(handler),
        ) as client:
            raw_provider = GitHubAppInstallationAccessTokenProvider(
                client=client,
                app_id="12345",
                private_key=private_pem,
                cache=InMemoryInstallationAccessTokenCache(
                    now=lambda: datetime.now(UTC).timestamp()
                ),
                now=lambda: datetime.now(UTC).timestamp(),
            )
            classified = TokenErrorClassifyingProvider(raw_provider)
            if status_code == 201:
                token = await classified.get_installation_access_token(17)
                assert token == INSTALLATION_TOKEN_CANARY
                return ""
            with pytest.raises(InstallationAccessTokenError) as exc_info:
                await classified.get_installation_access_token(17)
            return str(exc_info.value)

    with caplog.at_level(logging.DEBUG):
        error_text = asyncio.run(scenario())

    captured = capsys.readouterr()
    _assert_no_canaries(
        canaries,
        logs=_all_log_text(caplog),
        stdout=captured.out,
        stderr=captured.err,
        error_text=error_text,
    )


# ---------------------------------------------------------------------------
# 3. OAuth client secret + JWT signing private key canaries
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [200, 401, 403, 429, 500])
def test_oauth_client_secret_and_jwt_private_key_canaries_stay_out_of_logs_and_auth_responses(
    status_code: int,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """OAuth client secret and RS256 JWT private key never leak on callback or token errors."""
    jwt_private_pem, jwt_public_pem, jwt_private_chunk = _ephemeral_rsa_keys()
    canaries = (OAUTH_CLIENT_SECRET_CANARY, jwt_private_pem, jwt_private_chunk)

    def oauth_handler(request: httpx.Request) -> httpx.Response:
        del request
        if status_code == 200:
            return httpx.Response(200, json={"access_token": "ghu_t307_user_canary"})
        return httpx.Response(
            status_code,
            json={
                "error": "server_error",
                "error_description": f"echo {OAUTH_CLIENT_SECRET_CANARY}",
            },
            headers={
                "X-Echo-Secret": OAUTH_CLIENT_SECRET_CANARY,
                "WWW-Authenticate": f"Bearer {OAUTH_CLIENT_SECRET_CANARY}",
            },
        )

    async def build_use_case(client: httpx.AsyncClient) -> ExchangeGitHubCode:
        return ExchangeGitHubCode(
            oauth=HttpGitHubOAuthClient(
                client,
                client_id="client-307",
                client_secret=OAUTH_CLIENT_SECRET_CANARY,
            ),
            profile=_FakeAuthProfile(),
            linker=_FakeAuthLinker(),
            uow_factory=_FakeAuthUow,
            issuer=Rs256AccessTokenIssuer(
                jwt_private_pem, issuer="dmc-268-api", audience="dmc-268-ui"
            ),
        )

    with caplog.at_level(logging.DEBUG):

        async def run_callback() -> tuple[int, str, str, str]:
            async with httpx.AsyncClient(
                base_url="https://github.test",
                transport=httpx.MockTransport(oauth_handler),
            ) as http_client:
                use_case = await build_use_case(http_client)
                app.dependency_overrides[auth_api.get_exchange_github_code] = lambda: use_case
                try:
                    test_client = TestClient(app)
                    resp = test_client.post(
                        "/api/auth/github/callback", json={"code": "oauth-code"}
                    )
                finally:
                    app.dependency_overrides.clear()
                # Also exercise JWT verification on both issued and tampered tokens.
                verifier = Rs256AccessTokenVerifier(
                    jwt_public_pem, issuer="dmc-268-api", audience="dmc-268-ui"
                )
                jwt_err = ""
                if resp.status_code == 200:
                    issued = resp.json()["accessToken"]
                    verifier.verify_token(issued)
                with pytest.raises(jwt.InvalidTokenError) as exc_info:
                    verifier.verify_token("not-a-valid-jwt")
                jwt_err = str(exc_info.value)
                return resp.status_code, resp.text, repr(dict(resp.headers)), jwt_err

        code, resp_text, resp_headers, jwt_err = asyncio.run(run_callback())

    if status_code == 200:
        assert code == 200
    else:
        assert code == 502

    # Direct HttpGitHubOAuthClient error path also never embeds the client secret.
    direct_err = ""
    if status_code != 200:

        async def run_direct() -> str:
            async with httpx.AsyncClient(
                base_url="https://github.test",
                transport=httpx.MockTransport(oauth_handler),
            ) as http_client:
                oauth = HttpGitHubOAuthClient(
                    http_client,
                    client_id="client-307",
                    client_secret=OAUTH_CLIENT_SECRET_CANARY,
                )
                with pytest.raises(GitHubProviderUnavailable) as exc_info:
                    await oauth.exchange_code("oauth-code")
                return str(exc_info.value)

        with caplog.at_level(logging.DEBUG):
            direct_err = asyncio.run(run_direct())

    captured = capsys.readouterr()
    _assert_no_canaries(
        canaries,
        logs=_all_log_text(caplog),
        stdout=captured.out,
        stderr=captured.err,
        response_body=resp_text,
        response_headers=resp_headers,
        jwt_error=jwt_err,
        direct_oauth_error=direct_err,
    )


# ---------------------------------------------------------------------------
# 4. LLM API key canary across 401/403/429/500 (body + headers) + all sinks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [401, 403, 429, 500])
def test_llm_api_key_canary_never_reaches_logs_trace_error_message_api_or_check_run(
    status_code: int,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """LLM key echoed in 401/403/429/500 body and headers never leaks to any run sink."""

    def echo_llm_error(request: httpx.Request) -> httpx.Response:
        key = request.headers.get("Authorization", "").removeprefix("Bearer ")
        return httpx.Response(
            status_code,
            json={"error": {"code": "auth_or_upstream", "message": f"rejected key {key}"}},
            headers={
                "X-Echo-Key": key,
                "WWW-Authenticate": f"Bearer {key}",
            },
        )

    with caplog.at_level(logging.DEBUG):
        failure, trace = _run_llm_gateway_call(
            echo_llm_error,
            review_ctx=_review_context("x = 1"),
            api_key=LLM_KEY_CANARY,
            expect_failure=True,
        )

    assert failure is not None
    error_message = str(failure)
    run_actions_json = json.dumps(
        [
            {"request": rec.request_json(), "response": rec.response_json()}
            for _, rec in trace.records
        ]
    )
    api_run_json = _run_detail_json(
        status=RunStatus.FAILED,
        error_code=failure.error_code.value,
        error_message=error_message,
    )
    check_run_json = _check_run_text(
        state="failed",
        error_code=failure.error_code.value,
    )

    captured = capsys.readouterr()
    _assert_no_canaries(
        (LLM_KEY_CANARY,),
        logs=_all_log_text(caplog),
        stdout=captured.out,
        stderr=captured.err,
        run_actions=run_actions_json,
        error_message=error_message,
        api_run=api_run_json,
        check_run=check_run_json,
    )


# ---------------------------------------------------------------------------
# 5. GitHub VCS error paths (401/403/429/500) echoing installation token
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status_code", [401, 403, 429, 500])
def test_github_vcs_error_paths_keep_installation_token_canary_out_of_sinks(
    status_code: int,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """GitHub 401/403/429/500 on VCS fetch echoing the installation token never leaks."""

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        return httpx.Response(
            status_code,
            json={"message": f"GitHub refused token {token}"},
            headers={
                "X-Echo-Token": token,
                "WWW-Authenticate": f"Bearer {token}",
            },
        )

    async def scenario() -> RunFailure:
        async with httpx.AsyncClient(
            base_url="https://api.github.test",
            transport=httpx.MockTransport(handler),
        ) as client:
            vcs = HttpGitHubVcsProvider(
                client=client,
                token_provider=StaticGitHubInstallationAccessTokenProvider(
                    INSTALLATION_TOKEN_CANARY
                ),
            )
            locator = PullRequestLocator(
                provider="github",
                installation_external_id=17,
                repository_external_id=101,
                repository_full_name="octo/repo",
                number=7,
            )
            try:
                await vcs.get_pull_request(locator, checkpoint=provider_checkpoint)
            except httpx.HTTPError as exc:
                return classify_vcs_error(exc, body=plain_error_body(exc))
            raise AssertionError("Expected httpx.HTTPError")

    with caplog.at_level(logging.DEBUG):
        failure = asyncio.run(scenario())

    api_run_json = _run_detail_json(
        status=RunStatus.FAILED,
        error_code=failure.error_code,
        error_message=failure.message,
    )
    check_run_json = _check_run_text(state="failed", error_code=failure.error_code)

    captured = capsys.readouterr()
    _assert_no_canaries(
        (INSTALLATION_TOKEN_CANARY,),
        logs=_all_log_text(caplog),
        stdout=captured.out,
        stderr=captured.err,
        error_message=failure.message,
        api_run=api_run_json,
        check_run=check_run_json,
    )


# ---------------------------------------------------------------------------
# 6. SEC-02 (#729): GitHub publish / PR-badge error responses echoing token
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("body_kind", ["json_message", "json_errors", "raw_text"])
@pytest.mark.parametrize("status_code", [401, 403, 429, 500])
def test_github_publish_error_echoing_installation_token_never_reaches_run_actions_or_error_message(
    status_code: int,
    body_kind: str,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """GitHub 401/403/429/500 echoing installation token during publish must not leak into DB."""

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if body_kind == "json_message":
            return httpx.Response(
                status_code,
                json={"message": f"Bad credentials for {token}"},
                headers={"X-Echo-Token": token},
            )
        if body_kind == "json_errors":
            return httpx.Response(
                status_code,
                json={"message": "Failed", "errors": [{"detail": f"token={token}"}]},
                headers={"X-Echo-Token": token},
            )
        return httpx.Response(
            status_code,
            content=f"upstream proxy error for {token}".encode(),
            headers={"Content-Type": "text/plain", "X-Echo-Token": token},
        )

    store = _CapturingStore(context())
    trace = Trace()

    async def no_sleep(_seconds: float) -> None:
        return None

    async def scenario() -> None:
        async with httpx.AsyncClient(
            base_url="https://api.github.test",
            transport=httpx.MockTransport(handler),
        ) as client:
            reviews_gateway = GitHubPullRequestReviewGateway(
                client=client,
                token_provider=StaticGitHubInstallationAccessTokenProvider(
                    INSTALLATION_TOKEN_CANARY
                ),
            )
            publisher = PublishRunReview(
                uow_factory=lambda: Uow(store),
                reviews=reviews_gateway,
                trace=trace,
                check_runs=None,
                sleep=no_sleep,
                now=lambda: NOW,
            )
            await publisher.execute(POINTER)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(scenario())

    assert store.state == "failed"
    api_run_json = _run_detail_json(
        status=RunStatus.FAILED,
        error_code=store.error_code,
        error_message=store.error_message,
    )
    check_run_json = _check_run_text(state=store.state, error_code=store.error_code)

    captured = capsys.readouterr()
    _assert_no_canaries(
        (INSTALLATION_TOKEN_CANARY,),
        logs=_all_log_text(caplog),
        stdout=captured.out,
        stderr=captured.err,
        run_actions=json.dumps(trace.records),
        error_message=store.error_message or "",
        api_run=api_run_json,
        check_run=check_run_json,
    )


@pytest.mark.parametrize("failing", ["reviews", "head", "post", "comments"])
def test_each_publication_request_redacts_the_token_before_the_cut(failing: str) -> None:
    """Every request hands its token over; a token on the 500-character cut leaves no prefix."""
    sha, pull = "a" * 40, "/repos/octo/repo/pulls/7"

    def respond(request: httpx.Request) -> httpx.Response:
        name, answer = {
            ("GET", f"{pull}/reviews"): ("reviews", httpx.Response(200, json=[])),
            ("GET", pull): ("head", httpx.Response(200, json={"head": {"sha": sha}})),
            ("POST", f"{pull}/reviews"): ("post", httpx.Response(200, json={"id": 1})),
            ("GET", f"{pull}/reviews/1/comments"): ("comments", httpx.Response(200, json=[])),
        }[request.method, request.url.path]
        token = request.headers["Authorization"].removeprefix("Bearer ")
        return httpx.Response(403, text="x" * 490 + token) if name == failing else answer

    async def scenario() -> None:
        async with httpx.AsyncClient(
            base_url="https://api.github.test", transport=httpx.MockTransport(respond)
        ) as client:
            gateway = GitHubPullRequestReviewGateway(
                client=client,
                token_provider=StaticGitHubInstallationAccessTokenProvider(
                    INSTALLATION_TOKEN_CANARY
                ),
            )
            submission = ReviewSubmission(17, "octo/repo", 7, sha, "COMMENT", "body", (), "f" * 64)
            await gateway.submit_review(submission, checkpoint=provider_checkpoint)

    with pytest.raises(PublishError) as caught:
        asyncio.run(scenario())
    assert str(caught.value) == "x" * 490 + "***"


@pytest.mark.parametrize("body_kind", ["json_message", "raw_text"])
@pytest.mark.parametrize("status_code", [401, 403, 429, 500])
def test_github_pr_badge_error_echoing_installation_token_never_reaches_run_actions(
    status_code: int,
    body_kind: str,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """GitHub 401/403/429/500 echoing installation token during badge write must not leak."""

    def handler(request: httpx.Request) -> httpx.Response:
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if body_kind == "json_message":
            return httpx.Response(
                status_code,
                json={"message": f"Badge refused for {token}"},
                headers={"X-Echo-Token": token},
            )
        return httpx.Response(
            status_code,
            content=f"badge upstream error for {token}".encode(),
            headers={"Content-Type": "text/plain", "X-Echo-Token": token},
        )

    class _Targets:
        async def for_run(self, run_id: UUID) -> PrDescriptionBadgeTarget | None:
            return PrDescriptionBadgeTarget(17, "octo/repo", 7) if run_id == RUN else None

    trace = Trace()

    async def scenario() -> None:
        async with httpx.AsyncClient(
            base_url="https://api.github.test",
            transport=httpx.MockTransport(handler),
        ) as client:
            badge = InsertPrDescriptionBadge(
                targets=_Targets(),
                github=GitHubPullRequestBody(
                    client=client,
                    token_provider=StaticGitHubInstallationAccessTokenProvider(
                        INSTALLATION_TOKEN_CANARY
                    ),
                ),
                trace=trace,
                api_public_url="https://api.example.test",
                now=lambda: NOW,
            )
            await badge.execute(RUN)

    with caplog.at_level(logging.DEBUG):
        asyncio.run(scenario())

    captured = capsys.readouterr()
    _assert_no_canaries(
        (INSTALLATION_TOKEN_CANARY,),
        logs=_all_log_text(caplog),
        stdout=captured.out,
        stderr=captured.err,
        run_actions=json.dumps(trace.records),
    )


# ---------------------------------------------------------------------------
# 7. Happy-path full sink check + secret-like diff line (TEST_PLAN §2.6)
# ---------------------------------------------------------------------------


def test_happy_path_and_secret_like_diff_line_keep_secrets_and_client_code_out_of_logs_and_sinks(
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Wired secrets (token, LLM key) and client diff line never leak in this unit path.

    All 6 secrets together across the live webhook -> Run -> worker -> publication chain are
    covered in ``tests/test_secret_canaries_e2e_postgres.py``.
    """
    infra_canaries = (
        INSTALLATION_TOKEN_CANARY,
        LLM_KEY_CANARY,
    )

    secret_ctx = _review_context(f'API_SECRET = "{DIFF_SECRET_LINE_CANARY}"')
    prompt = PromptBuilder().build_prompt(secret_ctx)
    assert DIFF_SECRET_LINE_CANARY in prompt.user

    valid_answer = json.dumps(
        {
            "findings": [
                {
                    "path": "src/app.py",
                    "line": 3,
                    "start_line": None,
                    "severity": "high",
                    "category": "security",
                    "title": "Hardcoded credential in source file",
                    "body": "Move credentials to environment configuration.",
                    "suggestion": None,
                    "confidence": 0.9,
                    "rule_name": None,
                }
            ],
            "summary": {
                "problem": "A credential is hardcoded in source code.",
                "done_well": "The change is isolated to one line.",
                "effort": "small",
            },
        }
    )

    posted_payloads: list[str] = []

    def github_happy_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Authorization") == f"Bearer {INSTALLATION_TOKEN_CANARY}"
        if request.method in ("POST", "PATCH"):
            posted_payloads.append(request.content.decode("utf-8", errors="replace"))
        path = request.url.path
        if path.endswith("/pulls/7/reviews") and request.method == "GET":
            return httpx.Response(200, json=[])
        if path.endswith("/pulls/7") and request.method == "GET":
            return httpx.Response(200, json={"head": {"sha": HEAD}})
        if path.endswith("/pulls/7/reviews") and request.method == "POST":
            return httpx.Response(201, json={"id": 701})
        if path.endswith("/pulls/7/reviews/701/comments") and request.method == "GET":
            return httpx.Response(200, json=[{"id": 901}])
        if path.endswith("/check-runs") and request.method == "GET":
            return httpx.Response(200, json={"check_runs": []})
        if path.endswith("/check-runs") and request.method == "POST":
            return httpx.Response(201, json={"id": 801})
        raise AssertionError(f"Unexpected GitHub call: {request.method} {path}")

    store = _CapturingStore(context())
    publish_trace = Trace()

    async def publish_scenario() -> None:
        async with httpx.AsyncClient(
            base_url="https://api.github.test",
            transport=httpx.MockTransport(github_happy_handler),
        ) as client:
            token_provider = StaticGitHubInstallationAccessTokenProvider(INSTALLATION_TOKEN_CANARY)
            publish_use_case = PublishRunReview(
                uow_factory=lambda: Uow(store),
                reviews=GitHubPullRequestReviewGateway(
                    client=client, token_provider=token_provider
                ),
                trace=publish_trace,
                check_runs=GitHubCheckRunGateway(client=client, token_provider=token_provider),
                now=lambda: NOW,
            )
            await publish_use_case.execute(POINTER)

    with caplog.at_level(logging.DEBUG):
        _, ok_llm_trace = _run_llm_gateway_call(
            lambda _req: completion(valid_answer),
            review_ctx=secret_ctx,
            api_key=LLM_KEY_CANARY,
            expect_failure=False,
        )
        asyncio.run(publish_scenario())
        # Also exercise an LLM failure path while the secret-like diff line is in the prompt.
        _, fail_llm_trace = _run_llm_gateway_call(
            lambda _req: httpx.Response(500, json={"error": {"message": "upstream failure"}}),
            review_ctx=secret_ctx,
            api_key=LLM_KEY_CANARY,
            expect_failure=True,
        )

    assert store.state == "succeeded"
    published_review_text = "\n".join(posted_payloads)
    api_run_json = _run_detail_json(
        status=RunStatus.SUCCEEDED,
        error_code=None,
        error_message=None,
        findings=[
            FindingView(
                comment=PublishedComment(
                    id=FINDING.finding_id,
                    file=FINDING.path,
                    old_line=None,
                    new_line=FINDING.line,
                    end_line=None,
                    severity=FINDING.severity,
                    category=FINDING.category,
                    title=FINDING.title,
                    body=FINDING.body,
                    rule_name=FINDING.rule_name,
                    created_at=NOW,
                ),
                side="RIGHT",
                suggestion=None,
                confidence=FINDING.confidence,
            )
        ],
        summary={"problem": "Defect found.", "done_well": "Clean structure.", "effort": "small"},
    )
    check_run_json = _check_run_text(
        state="succeeded",
        error_code=None,
        saved_summary={"problem": "Defect found.", "done_well": "Clean structure."},
    )
    all_run_actions = json.dumps(
        {
            "publish": publish_trace.records,
            "llm_ok": [
                {"request": rec.request_json(), "response": rec.response_json()}
                for _, rec in ok_llm_trace.records
            ],
            "llm_fail": [
                {"request": rec.request_json(), "response": rec.response_json()}
                for _, rec in fail_llm_trace.records
            ],
        }
    )

    captured = capsys.readouterr()
    log_text = _all_log_text(caplog)

    # 1. No infrastructure secret canary leaks into any sink.
    _assert_no_canaries(
        infra_canaries,
        logs=log_text,
        stdout=captured.out,
        stderr=captured.err,
        run_actions=all_run_actions,
        error_message=store.error_message or "",
        api_run=api_run_json,
        check_run=check_run_json,
        published_review_and_check_run=published_review_text,
    )
    # 2. Client diff code (including secret-like line) never reaches DEBUG logs or stdout (§2.6).
    _assert_no_canaries(
        (DIFF_SECRET_LINE_CANARY,),
        logs=log_text,
        stdout=captured.out,
        stderr=captured.err,
    )


# ---------------------------------------------------------------------------
# 8. Response-header logger guard & SEC-03 (#730) LLM-quoted diff code
# ---------------------------------------------------------------------------


def test_http_client_loggers_stay_quiet_at_debug() -> None:
    """configure_logging keeps httpx/httpcore at WARNING so response headers never log at DEBUG."""
    configure_logging("worker", level=logging.DEBUG)
    for name in ("httpx", "httpcore.connection", "httpcore.http11", "httpcore.http2"):
        assert not logging.getLogger(name).isEnabledFor(logging.INFO), name


@pytest.mark.xfail(strict=True, reason="#730: the retry warning quotes the provider error text")
def test_secret_like_diff_line_quoted_by_the_llm_stays_out_of_worker_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Client diff code quoted inside an LLM error message must not reach worker logs."""

    def quote_input(request: httpx.Request) -> httpx.Response:
        prompt = json.loads(request.content)["messages"][-1]["content"]
        quoted = prompt[prompt.index("API_SECRET") :][:60]
        return httpx.Response(500, json={"error": {"message": f"Invalid input: {quoted}"}})

    failure, _ = _run_llm_gateway_call(
        quote_input,
        review_ctx=_review_context(f'API_SECRET = "{DIFF_SECRET_LINE_CANARY}"'),
        api_key=LLM_KEY_CANARY,
        expect_failure=True,
    )
    assert failure is not None

    async def pipeline(_claimed: object) -> bool:
        raise failure

    with caplog.at_level(logging.DEBUG):
        asyncio.run(handler(FakeRun(), pipeline).execute(WORKER_RUN))
    assert "attempt 1 failed with llm_unavailable" in caplog.text
    # The log line as production writes it: ``JsonFormatter`` drops the text of ``exc_info``.
    formatter = JsonFormatter("worker")
    logs = "\n".join(formatter.format(record) for record in caplog.records)
    _assert_no_canaries((DIFF_SECRET_LINE_CANARY,), logs=logs)


def test_unexpected_exception_keeps_only_type_in_error_message_and_worker_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Unexpected exception text must not reach runs.error_message or worker WARNING logs."""
    canary = f"secret={INSTALLATION_TOKEN_CANARY} diff={DIFF_SECRET_LINE_CANARY}"

    async def pipeline(_claimed: object) -> bool:
        raise RuntimeError(canary)

    run_store = FakeRun()
    with caplog.at_level(logging.DEBUG):
        asyncio.run(handler(run_store, pipeline).execute(WORKER_RUN))
    assert "RuntimeError" in caplog.text
    formatter = JsonFormatter("worker")
    logs = "\n".join(formatter.format(record) for record in caplog.records)
    _assert_no_canaries(
        (INSTALLATION_TOKEN_CANARY, DIFF_SECRET_LINE_CANARY),
        logs=logs,
        error_message=run_store.error_message or "",
    )
