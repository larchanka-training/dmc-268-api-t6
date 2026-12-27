"""Unit tests for #447 Part 3: GitLab MR skip notes and Bitbucket STOPPED descriptions."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from app.modules.reviews.application.bitbucket_status import (
    bitbucket_status_payload,
)
from app.modules.reviews.application.check_runs import RunProviderCheckpoint, failure_reason
from app.modules.reviews.application.gitlab_skip_notes import (
    gitlab_skip_note_body,
    gitlab_skip_note_marker,
    notify_gitlab_skip_note,
)
from app.modules.reviews.application.publish_run_review import PublishContext, PublishError
from app.modules.reviews.infrastructure.gitlab_review_publication import (
    GitLabMergeRequestDiscussionGateway,
)
from app.modules.reviews.infrastructure.gitlab_skip_notes import SqlAlchemyGitLabSkipNotePublisher

HEAD = "a" * 40
STALE_HEAD = "b" * 40
TOKEN = "synthetic-authority-PAT-canary"


def _versions_response(head_sha: str = HEAD) -> httpx.Response:
    return httpx.Response(
        200,
        json=[
            {
                "id": 10,
                "head_commit_sha": head_sha,
                "base_commit_sha": "c" * 40,
                "start_commit_sha": "c" * 40,
            }
        ],
    )


def _publish_context(
    *,
    provider: str = "gitlab",
    state: str = "skipped",
    origin_active: bool = True,
    pr_open: bool = True,
    head_sha: str = HEAD,
    pr_head_sha: str = HEAD,
    project_id: int = 42,
) -> PublishContext:
    return PublishContext(
        run_id=uuid4(),
        state=state,
        cancel_requested=False,
        head_sha=head_sha,
        pr_head_sha=pr_head_sha,
        pr_open=pr_open,
        origin_active=origin_active,
        installation_id=7,
        repository_full_name="acme/service",
        pr_number=11,
        review_body="",
        findings=(),
        findings_hash="0" * 64,
        review_event=None,
        provider=provider,
        project_id=project_id,
        workspace_id=uuid4(),
    )


@pytest.mark.anyio
async def test_gitlab_post_skip_note_creates_once_per_casefolded_keyword() -> None:
    posted: list[dict[str, Any]] = []
    discussions: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/versions"):
            return _versions_response(HEAD)
        if request.method == "GET" and request.url.path.endswith("/discussions"):
            return httpx.Response(200, json=discussions, headers={"X-Total": str(len(discussions))})
        if request.method == "POST" and request.url.path.endswith("/discussions"):
            payload = json.loads(request.content)
            posted.append(payload)
            discussions.append(
                {"id": f"d-{len(posted)}", "notes": [{"id": len(posted), "body": payload["body"]}]}
            )
            return httpx.Response(
                201, json={"id": f"d-{len(posted)}", "notes": [{"id": len(posted)}]}
            )
        return httpx.Response(500)

    async with httpx.AsyncClient(
        base_url="https://gitlab.example.test", transport=httpx.MockTransport(handler)
    ) as client:
        gateway = GitLabMergeRequestDiscussionGateway(client=client, token=TOKEN)
        first = await gateway.post_skip_note(
            project_id=42, pr_number=11, head_sha=HEAD, keyword="WIP"
        )
        second = await gateway.post_skip_note(
            project_id=42, pr_number=11, head_sha=HEAD, keyword="wip"
        )
        third = await gateway.post_skip_note(
            project_id=42, pr_number=11, head_sha=HEAD, keyword="[skip review]"
        )

    assert first == 1
    assert second is None
    assert third == 2
    assert len(posted) == 2
    assert failure_reason("title_keyword_matched", "WIP") in posted[0]["body"]
    assert gitlab_skip_note_marker("WIP") in posted[0]["body"]
    assert gitlab_skip_note_marker("[skip review]") in posted[1]["body"]
    assert "position" not in posted[0]


@pytest.mark.anyio
async def test_gitlab_post_skip_note_refuses_stale_head() -> None:
    posts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal posts
        if request.url.path.endswith("/versions"):
            return _versions_response(STALE_HEAD)
        posts += 1
        return httpx.Response(201, json={"notes": [{"id": 1}]})

    async with httpx.AsyncClient(
        base_url="https://gitlab.example.test", transport=httpx.MockTransport(handler)
    ) as client:
        gateway = GitLabMergeRequestDiscussionGateway(client=client, token=TOKEN)
        with pytest.raises(PublishError):
            await gateway.post_skip_note(project_id=42, pr_number=11, head_sha=HEAD, keyword="WIP")
    assert posts == 0


def test_gitlab_skip_note_body_uses_only_configured_keyword() -> None:
    body = gitlab_skip_note_body("[skip review]")
    assert "`[skip review]`" in body
    assert gitlab_skip_note_marker("[skip review]") in body
    assert gitlab_skip_note_marker("[SKIP REVIEW]") == gitlab_skip_note_marker("[skip review]")


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("ctx_kwargs", "keyword", "expected_calls"),
    [
        ({}, "WIP", 1),
        ({"provider": "github"}, "WIP", 0),
        ({"provider": "bitbucket"}, "WIP", 0),
        ({"state": "failed"}, "WIP", 0),
        ({"origin_active": False}, "WIP", 0),
        ({"pr_open": False}, "WIP", 0),
        ({"pr_head_sha": STALE_HEAD}, "WIP", 0),
        ({}, None, 0),
    ],
)
async def test_gitlab_skip_note_publisher_filters_eligibility(
    ctx_kwargs: dict[str, Any], keyword: str | None, expected_calls: int
) -> None:
    ctx = _publish_context(**ctx_kwargs)
    calls: list[tuple[int, int, str, str]] = []

    class Store:
        async def publish_context(self, run_id: UUID) -> PublishContext | None:
            return ctx

        async def run_skip_keyword(self, run_id: UUID) -> str | None:
            return keyword

        async def provider_origin_active(self, run_id: UUID) -> bool:
            return True

    class Uow:
        runs = Store()

        async def __aenter__(self) -> Uow:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

    class Gateway:
        async def post_skip_note(
            self, *, project_id: int, pr_number: int, head_sha: str, keyword: str
        ) -> int | None:
            calls.append((project_id, pr_number, head_sha, keyword))
            return 1

    class Publications:
        @asynccontextmanager
        async def open(
            self, context: PublishContext, *, checkpoint: RunProviderCheckpoint
        ) -> AsyncIterator[Gateway]:
            await checkpoint()
            yield Gateway()

    publisher = SqlAlchemyGitLabSkipNotePublisher(
        uow_factory=Uow,
        publications=Publications(),  # type: ignore[arg-type]
    )
    await publisher.notify_title_keyword_skip(ctx.run_id)
    assert len(calls) == expected_calls
    if expected_calls:
        assert calls == [(42, 11, HEAD, "WIP")]


def test_notify_gitlab_skip_note_swallows_errors(caplog: pytest.LogCaptureFixture) -> None:
    class FailingGateway:
        async def notify_title_keyword_skip(self, run_id: UUID) -> None:
            raise RuntimeError("boom")

    with caplog.at_level(logging.ERROR):
        asyncio.run(notify_gitlab_skip_note(FailingGateway(), uuid4()))
    assert "GitLab skip note publication failed" in caplog.text


def test_bitbucket_status_description_reports_title_keyword_without_pr_title() -> None:
    payload = bitbucket_status_payload(
        workspace_id=uuid4(),
        repository_uuid=uuid4(),
        pr_number=7,
        head_sha=HEAD,
        source_branch="feat/wip",
        run_url="https://review.example/runs/one",
        state="skipped",
        error_code="title_keyword_matched",
        error_message="WIP",
    )
    assert payload["state"] == "STOPPED"
    assert payload["description"] == "AI review skipped: title keyword WIP"
    generic = bitbucket_status_payload(
        workspace_id=uuid4(),
        repository_uuid=uuid4(),
        pr_number=7,
        head_sha=HEAD,
        source_branch="feat/wip",
        run_url="https://review.example/runs/one",
        state="skipped",
    )
    assert generic["description"] == "AI review skipped"
    other_code = bitbucket_status_payload(
        workspace_id=uuid4(),
        repository_uuid=uuid4(),
        pr_number=7,
        head_sha=HEAD,
        source_branch="feat/wip",
        run_url="https://review.example/runs/one",
        state="skipped",
        error_code="rate_limited",
        error_message="hourly quota reached",
    )
    assert other_code["description"] == "AI review skipped"


def test_compose_worker_process_wires_provider_notifiers() -> None:
    from typing import cast

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.worker import WorkerSettings, compose_worker_process

    settings = WorkerSettings.from_environment(
        {
            "DATABASE_URL": "postgresql+psycopg://localhost/test",
            "RABBITMQ_URL": "amqp://localhost",
            "PORTAL_URL": "https://review.example",
        }
    )

    class GitLabResources:
        publications = object()

    class BitbucketResources:
        statuses = object()
        publications = object()
        status_reconciler = None

    gl = GitLabResources()
    bb = BitbucketResources()
    wired = compose_worker_process(
        settings=settings,
        session_factory=async_sessionmaker[AsyncSession](),
        queue=cast(Any, object()),
        github=None,
        gitlab=cast(Any, gl),
        bitbucket=cast(Any, bb),
        provider_factory=lambda _: cast(Any, object()),
    )
    assert isinstance(wired.handle_run._gitlab_skip_notes, SqlAlchemyGitLabSkipNotePublisher)
    assert wired.handle_run._gitlab_skip_notes._publications is gl.publications
    assert wired.handle_run._bitbucket_statuses is bb.statuses

    unwired = compose_worker_process(
        settings=settings,
        session_factory=async_sessionmaker[AsyncSession](),
        queue=cast(Any, object()),
        github=None,
        provider_factory=lambda _: cast(Any, object()),
    )
    assert unwired.handle_run._gitlab_skip_notes is None
    assert unwired.handle_run._bitbucket_statuses is None
