"""The public SVG of one pull request's latest review, over a fake port (#455)."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml  # type: ignore[import-untyped]
from fastapi.testclient import TestClient

from app.bootstrap.reviews_api import get_pull_request_badge
from app.main import app
from app.modules.reviews.api.badge import PULL_REQUEST_NUMBER_MAX
from app.modules.reviews.application.repository_badge import (
    BadgeRun,
    BadgeStatus,
    GetPullRequestBadge,
)
from app.modules.reviews.application.run_coverage import unavailable_run_coverage
from app.modules.reviews.application.saved_review_result import SavedReviewResult

BADGE_PATH = "/api/badges/github/{owner}/{repo}/pulls/{number}.svg"
BADGE_URL = "/api/badges/github/octo-org/hello.world/pulls/4242.svg"
REPO_BADGE_URL = "/api/badges/github/octo-org/hello.world.svg"
CACHE_CONTROL = "public, max-age=300"
SPEC = Path(__file__).resolve().parents[1] / "contracts" / "openapi.yaml"


def _saved(verdict: Any) -> SavedReviewResult:
    return SavedReviewResult(
        verdict=verdict, coverage=unavailable_run_coverage([], "a" * 40), summary={}
    )


class _Queries:
    def __init__(self, run: BadgeRun | None = None) -> None:
        self.run = run
        self.calls: list[tuple[str, int]] = []

    async def latest_succeeded_pull_run(self, full_name: str, number: int) -> BadgeRun | None:
        self.calls.append((full_name, number))
        return self.run


@pytest.fixture
def queries() -> Iterator[_Queries]:
    fake = _Queries()
    app.dependency_overrides[get_pull_request_badge] = lambda: GetPullRequestBadge(fake)
    yield fake
    app.dependency_overrides.pop(get_pull_request_badge)


@pytest.mark.parametrize(
    ("run", "text"),
    [
        (BadgeRun(False, (), _saved("clean")), "passed"),
        (BadgeRun(False, ("low",), _saved("attention")), "attention"),
        (BadgeRun(False, ("critical",), _saved("blocking")), "blocking"),
    ],
)
def test_this_pull_request_verdict_is_served_without_authorization(
    queries: _Queries, run: BadgeRun, text: str
) -> None:
    queries.run = run

    response = TestClient(app).get(BADGE_URL)

    assert response.status_code == 200
    assert response.headers["content-type"] == "image/svg+xml"
    assert response.headers["cache-control"] == CACHE_CONTROL
    assert f"<title>AI review: {text}</title>" in response.text
    assert "4242" not in response.text
    assert "octo-org" not in response.text
    assert queries.calls == [("octo-org/hello.world", 4242)]


def test_no_data_matches_the_repository_badge(queries: _Queries) -> None:
    response = TestClient(app).get(BADGE_URL)
    repository = TestClient(app).get(REPO_BADGE_URL)

    assert response.status_code == 200
    assert "<title>AI review: no data</title>" in response.text
    assert response.content == repository.content
    assert queries.calls == [("octo-org/hello.world", 4242)]


@pytest.mark.parametrize("number", ["0", "-1", "2147483648", "99999999999", "abc"])
def test_a_number_outside_int4_is_422_and_does_not_query(queries: _Queries, number: str) -> None:
    response = TestClient(app).get(f"/api/badges/github/octo-org/hello.world/pulls/{number}.svg")

    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["detail"][0]["loc"] == ["path", "number"]
    assert queries.calls == []


def test_the_int4_maximum_still_reaches_the_query(queries: _Queries) -> None:
    response = TestClient(app).get(
        f"/api/badges/github/octo-org/hello.world/pulls/{PULL_REQUEST_NUMBER_MAX}.svg"
    )

    assert response.status_code == 200
    assert queries.calls == [("octo-org/hello.world", PULL_REQUEST_NUMBER_MAX)]


def test_an_invalid_name_never_reaches_the_query() -> None:
    queries = _Queries(BadgeRun(False, ("high",), None))

    status = asyncio.run(GetPullRequestBadge(queries).execute("octo.org", "hello", 7))

    assert status is BadgeStatus.NO_DATA
    assert queries.calls == []


def test_the_spec_describes_the_pull_request_badge_without_bearer() -> None:
    spec = yaml.safe_load(SPEC.read_text(encoding="utf-8"))
    operation = spec["paths"][BADGE_PATH]["get"]

    number = next(item for item in operation["parameters"] if item["name"] == "number")

    assert operation["operationId"] == "getGithubPullRequestBadge"
    assert operation["security"] == []
    assert number["schema"]["minimum"] == 1
    assert number["schema"]["maximum"] == PULL_REQUEST_NUMBER_MAX
    assert "ValidationFailed" in operation["responses"]["422"]["$ref"]
    assert "image/svg+xml" in operation["responses"]["200"]["content"]
