"""Tests for automatic GitLab project webhook creation and deletion (#375 Part 2)."""

from __future__ import annotations

import json
import logging
from uuid import UUID

import httpx
import pytest

from app.modules.auth.application.scope import AuthScope
from app.modules.integrations.gitlab.application.manage_connection import (
    GitLabOriginPolicy,
)
from app.modules.integrations.gitlab.application.portal_connections import (
    DEFAULT_GITLAB_ORIGIN,
    ManageGitLabPortalConnections,
)
from app.modules.integrations.gitlab.infrastructure.project_hooks import GitLabProjectHooks
from app.modules.repositories.application.onboard_repository import DefaultRuleSet
from tests.test_gitlab_portal_connections import (
    SECRET_CANARY,
    TOKEN_CANARY,
    WORKSPACE_A,
    _client_for,
    _FakeCodec,
    _FakeProjects,
    _FakeStore,
    _FakeUow,
)


def _make_service(
    client: httpx.AsyncClient,
    store: _FakeStore | None = None,
) -> tuple[ManageGitLabPortalConnections, _FakeStore]:
    actual_store = store or _FakeStore()
    origin_policy = GitLabOriginPolicy(frozenset({DEFAULT_GITLAB_ORIGIN}))
    rules = {
        "backend": DefaultRuleSet(version=1, stack="backend", rules=[{"id": "b1", "text": "rule"}]),
        "frontend": DefaultRuleSet(
            version=1, stack="frontend", rules=[{"id": "f1", "text": "rule"}]
        ),
    }
    service = ManageGitLabPortalConnections(
        management_uow_factory=lambda: _FakeUow(actual_store),
        portal_uow_factory=lambda: _FakeUow(actual_store),
        codec=_FakeCodec(),
        projects=_FakeProjects(),
        origin_policy=origin_policy,
        rule_sets=rules,
        webhook_base_url="https://api.example.test",
        secret_factory=lambda: SECRET_CANARY,
        hooks=GitLabProjectHooks(client, origin_policy=origin_policy),
    )
    return service, actual_store


@pytest.mark.anyio
async def test_gitlab_hook_auto_created_on_connect_and_deleted_on_disconnect(
    caplog: pytest.LogCaptureFixture,
) -> None:
    seen: list[tuple[str, str, dict[str, object] | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, body, request.headers.get("PRIVATE-TOKEN")))
        if request.method == "POST":
            return httpx.Response(201, json={"id": 777})
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        service, store = _make_service(http)
        with caplog.at_level(logging.DEBUG):
            for client in _client_for(service, (WORKSPACE_A,)):
                created = client.post(
                    f"/api/workspaces/{WORKSPACE_A}/gitlab/connections",
                    json={"token": TOKEN_CANARY, "projectId": 42},
                )
                assert created.status_code == 201
                payload = created.json()
                inst_id = UUID(payload["id"])
                assert payload["webhook"] == {
                    "url": f"https://api.example.test/webhooks/gitlab/{inst_id}",
                    "events": ["Merge Request Hook"],
                    "secret": None,
                    "autoCreated": True,
                }
                assert SECRET_CANARY not in created.text
                assert TOKEN_CANARY not in created.text
                assert store.hook_ids[inst_id] == 777

                deleted = client.delete(
                    f"/api/workspaces/{WORKSPACE_A}/gitlab/connections/{inst_id}"
                )
                assert deleted.status_code == 200
                assert deleted.json() == {
                    "webhookRemoved": True,
                    "manualWebhookCleanupRequired": False,
                }
                assert store.connections_by_id[inst_id].revoked is True

    assert len(seen) == 2
    post_method, post_path, post_body, post_token = seen[0]
    assert post_method == "POST"
    assert post_path == "/api/v4/projects/42/hooks"
    assert post_token == TOKEN_CANARY
    assert post_body == {
        "url": f"https://api.example.test/webhooks/gitlab/{inst_id}",
        "token": SECRET_CANARY,
        "merge_requests_events": True,
        "push_events": False,
        "enable_ssl_verification": True,
    }
    del_method, del_path, _, del_token = seen[1]
    assert (del_method, del_path, del_token) == (
        "DELETE",
        "/api/v4/projects/42/hooks/777",
        TOKEN_CANARY,
    )
    assert TOKEN_CANARY not in caplog.text
    assert SECRET_CANARY not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("status_code", [403, 404, 429, 500])
async def test_gitlab_hook_connect_falls_back_to_manual_on_hook_error(
    status_code: int, caplog: pytest.LogCaptureFixture
) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        return httpx.Response(status_code, text=f"{TOKEN_CANARY} {SECRET_CANARY}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        service, store = _make_service(http)
        with caplog.at_level(logging.DEBUG):
            for client in _client_for(service, (WORKSPACE_A,)):
                created = client.post(
                    f"/api/workspaces/{WORKSPACE_A}/gitlab/connections",
                    json={"token": TOKEN_CANARY, "projectId": 42},
                )
    assert created.status_code == 201
    payload = created.json()
    inst_id = UUID(payload["id"])
    assert payload["webhook"] == {
        "url": f"https://api.example.test/webhooks/gitlab/{inst_id}",
        "events": ["Merge Request Hook"],
        "secret": SECRET_CANARY,
        "autoCreated": False,
    }
    assert inst_id not in store.hook_ids
    assert calls == ["POST /api/v4/projects/42/hooks"]
    assert TOKEN_CANARY not in caplog.text
    assert SECRET_CANARY not in caplog.text


@pytest.mark.anyio
async def test_gitlab_hook_delete_failure_still_revokes_and_requests_manual_cleanup(
    caplog: pytest.LogCaptureFixture,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, json={"id": 888})
        return httpx.Response(500, text=TOKEN_CANARY)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        service, store = _make_service(http)
        with caplog.at_level(logging.DEBUG):
            for client in _client_for(service, (WORKSPACE_A,)):
                created = client.post(
                    f"/api/workspaces/{WORKSPACE_A}/gitlab/connections",
                    json={"token": TOKEN_CANARY, "projectId": 42},
                )
                inst_id = UUID(created.json()["id"])
                deleted = client.delete(
                    f"/api/workspaces/{WORKSPACE_A}/gitlab/connections/{inst_id}"
                )
    assert deleted.status_code == 200
    assert deleted.json() == {
        "webhookRemoved": False,
        "manualWebhookCleanupRequired": True,
    }
    assert store.connections_by_id[inst_id].revoked is True
    assert TOKEN_CANARY not in caplog.text
    assert SECRET_CANARY not in caplog.text


@pytest.mark.anyio
async def test_gitlab_hook_delete_404_counts_as_removed() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(201, json={"id": 999})
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        service, _ = _make_service(http)
        scope = AuthScope(user_id=1, workspace_ids=(WORKSPACE_A,))
        conn = await service.connect(
            scope=scope, workspace_id=WORKSPACE_A, token=TOKEN_CANARY, project_id=42
        )
        assert conn.webhook_auto_created is True
        assert conn.webhook_secret is None
        res = await service.disconnect(
            scope=scope, workspace_id=WORKSPACE_A, installation_id=conn.installation_id
        )
    assert res.webhook_removed is True
    assert res.manual_webhook_cleanup_required is False
