"""compose_worker_process passes the pull request badge inserter into publication (#455)."""

from __future__ import annotations

from typing import Any, cast

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app import worker
from app.modules.reviews.application.pr_description_badge import InsertPrDescriptionBadge
from app.modules.reviews.infrastructure.github_pr_body import GitHubPullRequestBody
from app.modules.reviews.infrastructure.pr_description_badge_queries import (
    SqlAlchemyPrDescriptionBadgeTargets,
)

API_PUBLIC_URL = "https://api.test/"


def test_compose_worker_process_wires_the_pull_request_badge() -> None:
    bodies = GitHubPullRequestBody(
        client=cast(httpx.AsyncClient, object()),
        token_provider=cast(Any, object()),
    )
    settings = worker.WorkerSettings(
        database_url="unused",
        rabbitmq_url="unused",
        worker_id="worker-1",
        github_app_id="1",
        github_private_key="unused",
        github_api_url="https://api.github.test",
        portal_url="https://portal.test/",
        api_public_url=API_PUBLIC_URL,
    )
    github = worker.GitHubAdapters(
        vcs=cast(Any, object()),
        check_runs=cast(Any, object()),
        reviews=cast(Any, object()),
        eligibility=cast(Any, object()),
        run_source=lambda _run_id: cast(Any, None),
        pull_bodies=bodies,
    )

    process = worker.compose_worker_process(
        settings=settings,
        session_factory=cast(async_sessionmaker[AsyncSession], object()),
        queue=cast(Any, object()),
        github=github,
    )

    badge = process.publish_review._pr_badges
    assert isinstance(badge, InsertPrDescriptionBadge)
    assert badge._github is bodies
    assert badge._api_public_url == API_PUBLIC_URL
    assert isinstance(badge._targets, SqlAlchemyPrDescriptionBadgeTargets)
