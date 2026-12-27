"""Unit and route tests for workspace-scoped GitLab portal connections (#375)."""

from __future__ import annotations

import json
import logging
from uuid import UUID, uuid4

import httpx
import pytest

from app.bootstrap.gitlab import (
    _gitlab_runtime_from_environment,
    _gitlab_webhook_base_from_environment,
)
from app.modules.integrations.gitlab.application.manage_connection import (
    ConnectionSnapshot,
    CredentialEnvelope,
    GitLabManagementError,
    GitLabOriginPolicy,
)
from app.modules.integrations.gitlab.application.portal_connections import (
    DEFAULT_GITLAB_ORIGIN,
)
from app.modules.integrations.gitlab.infrastructure.project_details import GitLabProjectDetails
from tests.gitlab_portal_fakes import (
    SECRET_CANARY,
    TOKEN_CANARY,
    WORKSPACE_A,
    WORKSPACE_B,
    FakeProjects,
    build_portal_service,
    client_for_portal,
)


def test_discovery_returns_projects_and_never_echoes_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, _, projects = build_portal_service()
    with caplog.at_level(logging.DEBUG):
        for client in client_for_portal(service, (WORKSPACE_A,)):
            response = client.post(
                f"/api/workspaces/{WORKSPACE_A}/gitlab/discovery",
                json={"token": TOKEN_CANARY, "page": 1},
            )
    assert response.status_code == 200
    body = response.json()
    assert body == {
        "repositories": [
            {
                "id": 42,
                "pathWithNamespace": "acme/service",
                "defaultBranch": "main",
                "webUrl": "https://gitlab.com/acme/service",
                "isPrivate": True,
                "archived": False,
                "emptyRepo": False,
            }
        ],
        "nextPage": 2,
    }
    assert TOKEN_CANARY not in response.text
    assert TOKEN_CANARY not in caplog.text
    assert projects.calls == ["list:1"]


def test_discovery_invalid_token_returns_400_without_leaking_token(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, _, _ = build_portal_service(projects=FakeProjects(fail_auth="invalid_token"))
    with caplog.at_level(logging.DEBUG):
        for client in client_for_portal(service, (WORKSPACE_A,)):
            response = client.post(
                f"/api/workspaces/{WORKSPACE_A}/gitlab/discovery",
                json={"token": TOKEN_CANARY},
            )
    assert response.status_code == 400
    assert response.json() == {"detail": "invalid_token"}
    assert TOKEN_CANARY not in response.text
    assert TOKEN_CANARY not in caplog.text


def test_validation_error_redacts_gitlab_token() -> None:
    service, _, _ = build_portal_service()
    bad_token = f"{TOKEN_CANARY} with space"
    for client in client_for_portal(service, (WORKSPACE_A,)):
        response = client.post(
            f"/api/workspaces/{WORKSPACE_A}/gitlab/discovery",
            json={"token": bad_token},
        )
    assert response.status_code == 422
    assert TOKEN_CANARY not in response.text
    assert all("input" not in err for err in response.json()["detail"])


def test_connect_list_and_disconnect_lifecycle() -> None:
    service, store, _ = build_portal_service()
    for client in client_for_portal(service, (WORKSPACE_A,)):
        created = client.post(
            f"/api/workspaces/{WORKSPACE_A}/gitlab/connections",
            json={"token": TOKEN_CANARY, "projectId": 42},
        )
        assert created.status_code == 201
        payload = created.json()
        inst_id = UUID(payload["id"])
        assert payload["status"] == "awaiting_webhook"
        assert payload["intakeEnabled"] is True
        assert payload["webhook"] == {
            "url": f"https://api.example.test/webhooks/gitlab/{inst_id}",
            "events": ["Merge Request Hook"],
            "secret": SECRET_CANARY,
            "autoCreated": False,
        }
        assert TOKEN_CANARY not in created.text

        listed = client.get(f"/api/workspaces/{WORKSPACE_A}/gitlab/connections")
        assert listed.status_code == 200
        assert SECRET_CANARY not in listed.text
        assert TOKEN_CANARY not in listed.text
        assert listed.json()["connections"][0]["status"] == "awaiting_webhook"

        store.confirmed.add(inst_id)
        active = client.get(f"/api/workspaces/{WORKSPACE_A}/gitlab/connections")
        assert active.json()["connections"][0]["status"] == "active"

        deleted = client.delete(f"/api/workspaces/{WORKSPACE_A}/gitlab/connections/{inst_id}")
        assert deleted.status_code == 200
        assert deleted.json() == {
            "webhookRemoved": False,
            "manualWebhookCleanupRequired": False,
        }
        assert store.connections_by_id[inst_id].revoked is True

        listed_after = client.get(f"/api/workspaces/{WORKSPACE_A}/gitlab/connections")
        assert listed_after.json() == {"connections": []}


def test_connect_compensates_if_bind_fails() -> None:
    service, store, _ = build_portal_service(
        projects=FakeProjects(fail_fetch="project_unavailable")
    )
    for client in client_for_portal(service, (WORKSPACE_A,)):
        response = client.post(
            f"/api/workspaces/{WORKSPACE_A}/gitlab/connections",
            json={"token": TOKEN_CANARY, "projectId": 42},
        )
    assert response.status_code == 422
    assert response.json() == {"detail": "project_unavailable"}
    assert len(store.revoked_ids) == 1
    assert all(snap.revoked for snap in store.connections_by_id.values())


def test_foreign_workspace_rejected_across_all_routes() -> None:
    service, store, _ = build_portal_service()
    foreign_id = uuid4()
    store.connections_by_id[foreign_id] = ConnectionSnapshot(
        foreign_id,
        WORKSPACE_B,
        DEFAULT_GITLAB_ORIGIN,
        1,
        CredentialEnvelope("k1", b"cipher"),
        revoked=False,
        intake_enabled=True,
    )
    for client in client_for_portal(service, (WORKSPACE_A,)):
        assert (
            client.post(
                f"/api/workspaces/{WORKSPACE_B}/gitlab/discovery",
                json={"token": TOKEN_CANARY},
            ).status_code
            == 404
        )
        assert (
            client.post(
                f"/api/workspaces/{WORKSPACE_B}/gitlab/connections",
                json={"token": TOKEN_CANARY, "projectId": 42},
            ).status_code
            == 404
        )
        assert client.get(f"/api/workspaces/{WORKSPACE_B}/gitlab/connections").status_code == 404
        assert (
            client.delete(
                f"/api/workspaces/{WORKSPACE_A}/gitlab/connections/{foreign_id}"
            ).status_code
            == 404
        )
    assert store.connections_by_id[foreign_id].revoked is False


def test_bootstrap_helpers_fail_closed_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in (
        "GITLAB_CREDENTIAL_KEYS",
        "GITLAB_ACTIVE_KEY_ID",
        "GITLAB_ALLOWED_ORIGINS",
        "GITLAB_PRIVATE_ORIGINS",
        "GITLAB_WEBHOOK_BASE_URL",
        "API_PUBLIC_URL",
        "BITBUCKET_WEBHOOK_BASE_URL",
    ):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(Exception) as runtime_exc:
        _gitlab_runtime_from_environment()
    assert getattr(runtime_exc.value, "status_code", None) == 503
    with pytest.raises(Exception) as url_exc:
        _gitlab_webhook_base_from_environment()
    assert getattr(url_exc.value, "status_code", None) == 503


@pytest.mark.anyio
async def test_list_projects_parses_page_and_next_header() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if request.url.path == "/api/v4/user":
            return httpx.Response(200, json={"id": 7, "state": "active"})
        return httpx.Response(
            200,
            headers={"X-Next-Page": "3"},
            content=json.dumps(
                [
                    {
                        "id": 99,
                        "path_with_namespace": "team/app",
                        "default_branch": "main",
                        "web_url": "https://gitlab.com/team/app",
                        "visibility": "public",
                        "archived": False,
                        "empty_repo": False,
                    }
                ]
            ).encode("utf-8"),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = GitLabProjectDetails(
            client, origin_policy=GitLabOriginPolicy(frozenset({DEFAULT_GITLAB_ORIGIN}))
        )
        page = await adapter.list_projects(origin=DEFAULT_GITLAB_ORIGIN, token=TOKEN_CANARY, page=2)
    assert page.next_page == 3
    assert len(page.projects) == 1
    assert page.projects[0].id == 99
    assert page.projects[0].is_private is False
    assert any("page=2" in url for url in seen)
    assert all("simple=true" not in url for url in seen)


@pytest.mark.anyio
async def test_list_projects_maps_rate_limit_and_unauthorized() -> None:
    def rate_limit(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v4/user":
            return httpx.Response(200, json={"id": 7, "state": "active"})
        return httpx.Response(429, text=TOKEN_CANARY)

    async with httpx.AsyncClient(transport=httpx.MockTransport(rate_limit)) as client:
        adapter = GitLabProjectDetails(
            client, origin_policy=GitLabOriginPolicy(frozenset({DEFAULT_GITLAB_ORIGIN}))
        )
        with pytest.raises(GitLabManagementError) as exc:
            await adapter.list_projects(origin=DEFAULT_GITLAB_ORIGIN, token=TOKEN_CANARY)
    assert exc.value.code == "provider_rate_limited"
    assert TOKEN_CANARY not in str(exc.value)


def test_connect_rejects_non_member_without_creating_connection(
    caplog: pytest.LogCaptureFixture,
) -> None:
    service, store, projects = build_portal_service(
        projects=FakeProjects(fail_membership="project_access_denied")
    )
    with caplog.at_level(logging.DEBUG):
        for client in client_for_portal(service, (WORKSPACE_A,)):
            response = client.post(
                f"/api/workspaces/{WORKSPACE_A}/gitlab/connections",
                json={"token": TOKEN_CANARY, "projectId": 42},
            )
    assert response.status_code == 403
    assert response.json() == {"detail": "project_access_denied"}
    assert TOKEN_CANARY not in response.text
    assert TOKEN_CANARY not in caplog.text
    assert projects.calls == ["member:42"]
    assert store.connections_by_id == {}
    assert store.repos_by_id == {}
    assert store.revoked_ids == []


@pytest.mark.anyio
@pytest.mark.parametrize("access_level", [20, 30, 40, 50])
async def test_verify_project_membership_accepts_reporter_and_higher(
    access_level: int,
) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path == "/api/v4/user":
            return httpx.Response(200, json={"id": 7, "state": "active"})
        return httpx.Response(200, json={"id": 7, "access_level": access_level})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        adapter = GitLabProjectDetails(
            client, origin_policy=GitLabOriginPolicy(frozenset({DEFAULT_GITLAB_ORIGIN}))
        )
        await adapter.verify_project_membership(
            origin=DEFAULT_GITLAB_ORIGIN, token=TOKEN_CANARY, project_id=42
        )
    assert seen == ["/api/v4/user", "/api/v4/projects/42/members/all/7"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("status_code", "payload", "expected_code"),
    [
        (404, {"message": TOKEN_CANARY}, "project_access_denied"),
        (403, {"message": TOKEN_CANARY}, "project_access_denied"),
        (401, {"message": TOKEN_CANARY}, "invalid_token"),
        (429, {"message": TOKEN_CANARY}, "provider_rate_limited"),
        (500, {"message": TOKEN_CANARY}, "project_access_failed"),
        (200, {"id": 7, "access_level": 0}, "project_access_denied"),
        (200, {"id": 7, "access_level": 5}, "project_access_denied"),
        (200, {"id": 7, "access_level": 10}, "project_access_denied"),
        (200, {"id": 7, "access_level": 15}, "project_access_denied"),
        (200, {"id": 7, "access_level": "30"}, "project_access_failed"),
        (200, {"id": 7}, "project_access_failed"),
        (200, {"id": 999, "access_level": 50}, "project_access_failed"),
    ],
)
async def test_verify_project_membership_maps_denials_and_failures(
    status_code: int,
    payload: dict[str, object],
    expected_code: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v4/user":
            return httpx.Response(200, json={"id": 7, "state": "active"})
        return httpx.Response(status_code, json=payload)

    with caplog.at_level(logging.DEBUG):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = GitLabProjectDetails(
                client, origin_policy=GitLabOriginPolicy(frozenset({DEFAULT_GITLAB_ORIGIN}))
            )
            with pytest.raises(GitLabManagementError) as exc:
                await adapter.verify_project_membership(
                    origin=DEFAULT_GITLAB_ORIGIN, token=TOKEN_CANARY, project_id=42
                )
    assert exc.value.code == expected_code
    assert TOKEN_CANARY not in str(exc.value)
    assert TOKEN_CANARY not in caplog.text


@pytest.mark.anyio
async def test_verify_project_membership_maps_transport_error_and_bad_json() -> None:
    def transport_error(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v4/user":
            return httpx.Response(200, json={"id": 7, "state": "active"})
        raise httpx.ConnectError(TOKEN_CANARY)

    def bad_json(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v4/user":
            return httpx.Response(200, json={"id": 7, "state": "active"})
        return httpx.Response(200, text="not-json")

    for handler in (transport_error, bad_json):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            adapter = GitLabProjectDetails(
                client, origin_policy=GitLabOriginPolicy(frozenset({DEFAULT_GITLAB_ORIGIN}))
            )
            with pytest.raises(GitLabManagementError) as exc:
                await adapter.verify_project_membership(
                    origin=DEFAULT_GITLAB_ORIGIN, token=TOKEN_CANARY, project_id=42
                )
        assert exc.value.code == "project_access_failed"
        assert TOKEN_CANARY not in str(exc.value)


@pytest.mark.anyio
async def test_manage_gitlab_connection_bind_project_skips_membership_check() -> None:
    from app.modules.integrations.gitlab.application.manage_connection import ManageGitLabConnection
    from app.modules.repositories.application.onboard_repository import DefaultRuleSet
    from tests.gitlab_portal_fakes import FakeCodec, FakeStore, FakeUow

    store = FakeStore()
    projects = FakeProjects(fail_membership="project_access_denied")
    manager = ManageGitLabConnection(
        uow_factory=lambda: FakeUow(store),
        codec=FakeCodec(),
        projects=projects,
        origin_policy=GitLabOriginPolicy(frozenset({DEFAULT_GITLAB_ORIGIN})),
        rule_sets={
            "backend": DefaultRuleSet(
                version=1, stack="backend", rules=[{"id": "b1", "text": "rule"}]
            ),
            "frontend": DefaultRuleSet(
                version=1, stack="frontend", rules=[{"id": "f1", "text": "rule"}]
            ),
        },
    )
    inst_id = uuid4()
    await manager.create(
        installation_id=inst_id,
        workspace_id=WORKSPACE_A,
        instance_origin=DEFAULT_GITLAB_ORIGIN,
        token=TOKEN_CANARY,
        webhook_secret=SECRET_CANARY,
    )
    await manager.bind_project(installation_id=inst_id, project_id=42)
    assert "member:42" not in projects.calls
    assert projects.calls == ["authenticate", "fetch:42"]
