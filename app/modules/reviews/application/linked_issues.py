"""Collect and persist linked GitHub issues as an immutable run snapshot (#433 Part 1).

Links are gathered from the PR description (``#N``, ``owner/repo#N``, and GitHub issue
URLs) plus GraphQL ``closingIssuesReferences``. Network calls stay outside database
transactions, pass through the run's provider checkpoint, and store the first attempt's
snapshot in ``run_linked_issues`` so retries never re-read mutable issue text.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from app.common.application.unit_of_work import UnitOfWork
from app.modules.reviews.application.check_runs import RunProviderCheckpoint
from app.modules.reviews.application.vcs_diff import PullRequestLocator

_LOGGER = logging.getLogger(__name__)

TRUNCATION_MARKER = "\n\n[truncated]"
DEFAULT_MAX_LINKED_ISSUES = 3
DEFAULT_MAX_LINKED_ISSUE_BODY_BYTES = 8192

IssueSource = Literal["description", "closing_reference"]

# Strip HTML comments and fenced/inline code before scanning prose so injected or quoted
# references never occupy the capped candidate list. ``\Z`` avoids quadratic backtracking on
# an unclosed delimiter.
_NOT_PROSE = re.compile(r"<!--.*?(?:-->|\Z)|```.*?(?:```|\Z)|`[^`\n]*`", re.DOTALL)

# Combined scanner preserves source order and prevents URLs or cross-repo refs from
# also matching as local ``#N`` references. Issue numbers are capped at 10 digits.
_ISSUE_REF_PATTERN = re.compile(
    r"(?P<url>https?://(?:www\.)?github\.com/"
    r"(?P<url_owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/"
    r"(?P<url_repo>[A-Za-z0-9._-]{1,100})/issues/(?P<url_num>[1-9][0-9]{0,9})\b)"
    r"|(?P<other_url>https?://\S+)"
    r"|(?<![A-Za-z0-9_./-])(?P<cross_owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))/"
    r"(?P<cross_repo>[A-Za-z0-9._-]{1,100})#(?P<cross_num>[1-9][0-9]{0,9})\b"
    r"|(?<![A-Za-z0-9_./&#-])#(?P<local_num>[1-9][0-9]{0,9})\b"
)


@dataclass(frozen=True)
class LinkedIssuesSettings:
    """Bounded limits for collecting linked GitHub issues per review run."""

    max_count: int = DEFAULT_MAX_LINKED_ISSUES
    max_body_bytes: int = DEFAULT_MAX_LINKED_ISSUE_BODY_BYTES

    def __post_init__(self) -> None:
        if self.max_count < 0:
            raise ValueError("LINKED_ISSUES_MAX_COUNT must be non-negative")
        if self.max_body_bytes < 0:
            raise ValueError("LINKED_ISSUES_MAX_BODY_BYTES must be non-negative")

    @classmethod
    def from_environment(cls, env: Mapping[str, str]) -> LinkedIssuesSettings:
        def parse_int(name: str, default: int) -> int:
            raw = env.get(name)
            if raw is None or raw == "":
                return default
            try:
                value = int(raw)
            except ValueError:
                raise RuntimeError(f"{name} must be a non-negative integer") from None
            if value < 0:
                raise RuntimeError(f"{name} must be a non-negative integer")
            return value

        return cls(
            max_count=parse_int("LINKED_ISSUES_MAX_COUNT", DEFAULT_MAX_LINKED_ISSUES),
            max_body_bytes=parse_int(
                "LINKED_ISSUES_MAX_BODY_BYTES", DEFAULT_MAX_LINKED_ISSUE_BODY_BYTES
            ),
        )


@dataclass(frozen=True)
class LinkedIssueRef:
    repository_full_name: str
    number: int
    source: IssueSource


@dataclass(frozen=True)
class LinkedIssueSnapshotItem:
    repository_full_name: str
    number: int
    title: str
    body: str
    truncated: bool
    url: str
    source: IssueSource

    def to_json(self) -> dict[str, object]:
        return {
            "repository": self.repository_full_name,
            "number": self.number,
            "title": self.title,
            "body": self.body,
            "truncated": self.truncated,
            "url": self.url,
            "source": self.source,
        }

    @classmethod
    def from_json(cls, data: Mapping[str, object]) -> LinkedIssueSnapshotItem:
        repo = data["repository"]
        number = data["number"]
        title = data["title"]
        body = data["body"]
        truncated = data["truncated"]
        url = data["url"]
        source = data["source"]
        if (
            not isinstance(repo, str)
            or type(number) is not int
            or not isinstance(title, str)
            or not isinstance(body, str)
            or type(truncated) is not bool
            or not isinstance(url, str)
            or source not in ("description", "closing_reference")
        ):
            raise ValueError("Invalid stored linked issue snapshot item")
        return cls(
            repository_full_name=repo,
            number=number,
            title=title,
            body=body,
            truncated=truncated,
            url=url,
            source=source,
        )


class LinkedIssuesProvider(Protocol):
    async def get_repository_private(
        self, locator: PullRequestLocator, *, checkpoint: RunProviderCheckpoint
    ) -> bool | None: ...

    async def get_closing_issue_refs(
        self, locator: PullRequestLocator, *, checkpoint: RunProviderCheckpoint
    ) -> tuple[LinkedIssueRef, ...]: ...

    async def get_linked_issue(
        self,
        locator: PullRequestLocator,
        ref: LinkedIssueRef,
        *,
        pr_is_private: bool,
        checkpoint: RunProviderCheckpoint,
    ) -> LinkedIssueSnapshotItem | None: ...


class LinkedIssuesStore(Protocol):
    async def load_linked_issues(
        self, run_id: UUID
    ) -> tuple[LinkedIssueSnapshotItem, ...] | None: ...

    async def save_linked_issues(
        self, run_id: UUID, issues: tuple[LinkedIssueSnapshotItem, ...]
    ) -> tuple[LinkedIssueSnapshotItem, ...]: ...


class LinkedIssuesUnitOfWork(UnitOfWork, Protocol):
    @property
    def linked_issues(self) -> LinkedIssuesStore: ...


def parse_issue_refs(description: str | None, *, current_repo: str) -> tuple[LinkedIssueRef, ...]:
    """Parse unique GitHub issue references from a PR description in appearance order."""
    if not description:
        return ()
    refs: list[LinkedIssueRef] = []
    seen: set[tuple[str, int]] = set()
    for match in _ISSUE_REF_PATTERN.finditer(_NOT_PROSE.sub(" ", description)):
        if match.group("other_url") is not None:
            continue
        if match.group("url") is not None:
            owner, repo = match.group("url_owner"), match.group("url_repo")
            if repo in {".", ".."}:
                continue
            full_name = f"{owner}/{repo}"
            number = int(match.group("url_num"))
        elif match.group("cross_owner") is not None:
            owner, repo = match.group("cross_owner"), match.group("cross_repo")
            if repo in {".", ".."}:
                continue
            full_name = f"{owner}/{repo}"
            number = int(match.group("cross_num"))
        else:
            full_name = current_repo
            number = int(match.group("local_num"))
        key = (full_name.casefold(), number)
        if key in seen:
            continue
        seen.add(key)
        refs.append(LinkedIssueRef(full_name, number, "description"))
    return tuple(refs)


def truncate_issue_body(body: str | None, max_bytes: int) -> tuple[str, bool]:
    """Truncate UTF-8 issue text to at most ``max_bytes`` bytes with a truncation marker."""
    if not body:
        return "", False
    if max_bytes <= 0:
        return "", True
    encoded = body.encode("utf-8")
    if len(encoded) <= max_bytes:
        return body, False
    marker = TRUNCATION_MARKER.encode("utf-8")
    if len(marker) >= max_bytes:
        return encoded[:max_bytes].decode("utf-8", errors="ignore"), True
    prefix = encoded[: max_bytes - len(marker)].decode("utf-8", errors="ignore")
    return prefix + TRUNCATION_MARKER, True


def _deduplicate_refs(*groups: tuple[LinkedIssueRef, ...]) -> tuple[LinkedIssueRef, ...]:
    merged: list[LinkedIssueRef] = []
    seen: set[tuple[str, int]] = set()
    for group in groups:
        for ref in group:
            key = (ref.repository_full_name.casefold(), ref.number)
            if key in seen:
                continue
            seen.add(key)
            merged.append(ref)
    return tuple(merged)


class CollectLinkedIssues:
    """Resolve and freeze linked GitHub issues for one run outside DB transactions."""

    def __init__(
        self,
        *,
        provider: LinkedIssuesProvider,
        uow: Callable[[], LinkedIssuesUnitOfWork],
        settings: LinkedIssuesSettings | None = None,
    ) -> None:
        self._provider = provider
        self._uow = uow
        self._settings = settings or LinkedIssuesSettings()

    async def _load(self, run_id: UUID) -> tuple[LinkedIssueSnapshotItem, ...] | None:
        async with self._uow() as uow:
            return await uow.linked_issues.load_linked_issues(run_id)

    async def _save(
        self, run_id: UUID, issues: tuple[LinkedIssueSnapshotItem, ...]
    ) -> tuple[LinkedIssueSnapshotItem, ...]:
        async with self._uow() as uow:
            stored = await uow.linked_issues.save_linked_issues(run_id, issues)
            await uow.commit()
            return stored

    async def execute(
        self,
        run_id: UUID,
        locator: PullRequestLocator,
        description: str | None,
        *,
        checkpoint: RunProviderCheckpoint,
    ) -> tuple[LinkedIssueSnapshotItem, ...]:
        if locator.provider != "github":
            return ()
        existing = await self._load(run_id)
        if existing is not None:
            return existing
        if self._settings.max_count == 0:
            return await self._save(run_id, ())

        closing_refs = await self._provider.get_closing_issue_refs(locator, checkpoint=checkpoint)
        description_refs = parse_issue_refs(description, current_repo=locator.repository_full_name)
        candidates = _deduplicate_refs(closing_refs, description_refs)
        if not candidates:
            return await self._save(run_id, ())

        pr_is_private = await self._provider.get_repository_private(locator, checkpoint=checkpoint)
        if pr_is_private is None:
            _LOGGER.warning(
                "Skipping linked issues for run_id=%s repository=%s: visibility unavailable",
                run_id,
                locator.repository_full_name,
            )
            return await self._save(run_id, ())

        collected: list[LinkedIssueSnapshotItem] = []
        for ref in candidates[: self._settings.max_count * 4]:
            if len(collected) >= self._settings.max_count:
                break
            item = await self._provider.get_linked_issue(
                locator, ref, pr_is_private=pr_is_private, checkpoint=checkpoint
            )
            if item is None:
                continue
            body, truncated = truncate_issue_body(item.body, self._settings.max_body_bytes)
            collected.append(
                LinkedIssueSnapshotItem(
                    repository_full_name=item.repository_full_name,
                    number=item.number,
                    title=item.title,
                    body=body,
                    truncated=truncated,
                    url=item.url,
                    source=item.source,
                )
            )
        return await self._save(run_id, tuple(collected))
