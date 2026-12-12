"""Put one marked badge at the start of a GitHub pull request description (#455).

The image shows this pull request's verdict. The repository README badge does not.
A GitHub refusal is recorded and does not change the run: the review is already published.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol
from urllib.parse import quote
from uuid import UUID

from app.common.application.github_repository_name import is_github_repository_full_name
from app.modules.reviews.application.run_trace import RunTrace

_LOGGER = logging.getLogger(__name__)

_START = "<!-- ai-review-badge -->"
_END = "<!-- /ai-review-badge -->"
BADGE_TOOL = "github.pr_description_badge"


def pull_request_badge_url(api_public_url: str, full_name: str, pr_number: int) -> str:
    """Absolute image address. A name GitHub cannot have is refused before any request."""
    if pr_number < 1 or not is_github_repository_full_name(full_name):
        raise ValueError("pull request badge address is not a public GitHub pull request")
    owner, _, repo = full_name.partition("/")
    base = api_public_url.rstrip("/")
    return (
        f"{base}/api/badges/github/{quote(owner, safe='')}/{quote(repo, safe='')}"
        f"/pulls/{pr_number}.svg"
    )


def _badge_block(image_url: str, line_break: str = "\n") -> str:
    return f"{_START}{line_break}![AI review]({image_url}){line_break}{_END}"


def _block_is_already_first_and_matches(description: str, image_url: str) -> bool:
    """The marked block is already first and is this image.

    Newlines inside the markers are compared as ``\\n``, so a GitHub ``\\r\\n`` body matches
    without a write. A later well-formed badge block does not: it would still be removed.
    """
    normalized = description.replace("\r\n", "\n")
    block = _badge_block(image_url)
    if not normalized.startswith(block):
        return False
    rest = normalized[len(block) :]
    if rest.startswith("\n"):
        rest = rest[1:]
    elif rest != "":
        return False
    return _without_badge_blocks(rest) == rest


def _one_image(inner: str) -> bool:
    """A marked block is one image line. Anything else is the author's text."""
    lines = [line.strip() for line in inner.splitlines() if line.strip()]
    if len(lines) != 1 or not lines[0].startswith("![") or "](" not in lines[0]:
        return False
    alt, _, target = lines[0][2:].partition("](")
    return (
        "\n" not in alt and target.endswith(")") and ")" not in target[:-1] and "\n" not in target
    )


def _without_badge_blocks(text: str) -> str:
    """Drop every well-formed badge block and the single separator newline after it."""
    pieces: list[str] = []
    cursor = 0
    while True:
        start = text.find(_START, cursor)
        if start < 0:
            pieces.append(text[cursor:])
            return "".join(pieces)
        end_marker = text.find(_END, start + len(_START))
        if end_marker < 0:
            pieces.append(text[cursor:])
            return "".join(pieces)
        end = end_marker + len(_END)
        if not _one_image(text[start + len(_START) : end_marker]):
            pieces.append(text[cursor:end])
            cursor = end
            continue
        pieces.append(text[cursor:start])
        if text.startswith("\r\n", end):
            end += 2
        elif text.startswith("\n", end):
            end += 1
        cursor = end


def description_with_badge(description: str | None, image_url: str) -> str | None:
    """The description with one block at the start, or None when that is already the text.

    Characters outside a well-formed badge block stay in order, unchanged.
    """
    original = "" if description is None else description
    if original and _block_is_already_first_and_matches(original, image_url):
        return None
    line_break = "\r\n" if "\r\n" in original else "\n"
    rest = _without_badge_blocks(original)
    block = _badge_block(image_url, line_break)
    updated = block if rest == "" else f"{block}{line_break}{rest}"
    if updated == original:
        return None
    return updated


class PullRequestBodyError(Exception):
    """GitHub refused to read or write the description. ``http_status`` None is transport."""

    def __init__(self, http_status: int | None, message: str) -> None:
        super().__init__(message)
        self.http_status = http_status


@dataclass(frozen=True)
class PrDescriptionBadgeTarget:
    installation_id: int
    full_name: str
    pr_number: int


class PrDescriptionBadgeTargets(Protocol):
    async def for_run(self, run_id: UUID) -> PrDescriptionBadgeTarget | None:
        """None unless the flag is on and the repository is confirmed public (#454)."""
        ...


class PullRequestBody(Protocol):
    async def read_body(self, target: PrDescriptionBadgeTarget) -> str | None: ...

    async def write_body(self, target: PrDescriptionBadgeTarget, body: str) -> None: ...


class InsertPrDescriptionBadge:
    """One read, and one write only when the marked block is not already right."""

    def __init__(
        self,
        *,
        targets: PrDescriptionBadgeTargets,
        github: PullRequestBody,
        trace: RunTrace,
        api_public_url: str | None,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._targets = targets
        self._github = github
        self._trace = trace
        self._api_public_url = api_public_url
        self._now = now

    async def execute(self, run_id: UUID) -> None:
        target = await self._targets.for_run(run_id)
        if target is None:
            return
        if not self._api_public_url:
            _LOGGER.warning(
                "Pull request description badge skipped: API_PUBLIC_URL is unset run_id=%s",
                run_id,
            )
            await self._trace.record(
                run_id,
                BADGE_TOOL,
                {"pr_number": target.pr_number},
                {"skipped": "api_public_url_unset"},
                self._now(),
                0,
            )
            return
        image_url = pull_request_badge_url(self._api_public_url, target.full_name, target.pr_number)
        started_at = self._now()
        started = asyncio.get_running_loop().time()
        try:
            current = await self._github.read_body(target)
            updated = description_with_badge(current, image_url)
            if updated is None:
                response: object = {"unchanged": True}
            else:
                await self._github.write_body(target, updated)
                response = {"replaced": True}
        except PullRequestBodyError as exc:
            _LOGGER.warning(
                "Pull request description badge refused run_id=%s http_status=%s",
                run_id,
                exc.http_status,
            )
            response = {"error": {"http_status": exc.http_status, "message": str(exc)[:1000]}}
        await self._trace.record(
            run_id,
            BADGE_TOOL,
            {"pr_number": target.pr_number},
            response,
            started_at,
            int((asyncio.get_running_loop().time() - started) * 1000),
        )
