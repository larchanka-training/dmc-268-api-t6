"""The status a public repository badge shows, read without a signed-in user (#454)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from app.common.application.github_repository_name import is_github_repository_full_name
from app.modules.reviews.application.list_pulls import run_verdict
from app.modules.reviews.application.saved_review_result import SavedReviewResult


class BadgeStatus(StrEnum):
    PASSED = "passed"
    ATTENTION = "attention"
    BLOCKING = "blocking"
    NO_DATA = "no data"


_STATUS_OF_VERDICT = {
    "clean": BadgeStatus.PASSED,
    "attention": BadgeStatus.ATTENTION,
    "blocking": BadgeStatus.BLOCKING,
}


@dataclass(frozen=True)
class BadgeRun:
    """What the verdict of a succeeded run is derived from."""

    summary_only: bool
    published_severities: tuple[str, ...]
    saved_result: SavedReviewResult | None


class RepositoryBadgeQueries(Protocol):
    async def latest_succeeded_run(self, full_name: str) -> BadgeRun | None:
        """The last succeeded run of the one public repository with this name.

        ``None`` for every other case, so that a private repository cannot be told from an
        unknown one.
        """
        ...


class PullRequestBadgeQueries(Protocol):
    async def latest_succeeded_pull_run(self, full_name: str, number: int) -> BadgeRun | None:
        """The last succeeded run of this pull request on the one public repository.

        ``None`` for every other case, the same as ``latest_succeeded_run``.
        """
        ...


class GetRepositoryBadge:
    def __init__(self, queries: RepositoryBadgeQueries) -> None:
        self._queries = queries

    async def execute(self, owner: str, repo: str) -> BadgeStatus:
        """An anonymous address: a name GitHub cannot have is simply a repository we don't know."""
        full_name = f"{owner}/{repo}"
        if not is_github_repository_full_name(full_name):
            return BadgeStatus.NO_DATA
        # No fallback to an older run: the badge shows the latest review or nothing.
        return _status_of(await self._queries.latest_succeeded_run(full_name))


def _status_of(run: BadgeRun | None) -> BadgeStatus:
    if run is None:
        return BadgeStatus.NO_DATA
    verdict = run_verdict("succeeded", run.summary_only, run.published_severities, run.saved_result)
    return BadgeStatus.NO_DATA if verdict is None else _STATUS_OF_VERDICT[verdict]


class GetPullRequestBadge:
    """The verdict of this pull request, not of the repository's latest run (#455)."""

    def __init__(self, queries: PullRequestBadgeQueries) -> None:
        self._queries = queries

    async def execute(self, owner: str, repo: str, number: int) -> BadgeStatus:
        full_name = f"{owner}/{repo}"
        if number < 1 or not is_github_repository_full_name(full_name):
            return BadgeStatus.NO_DATA
        return _status_of(await self._queries.latest_succeeded_pull_run(full_name, number))
