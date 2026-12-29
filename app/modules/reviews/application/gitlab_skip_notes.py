"""Author-facing GitLab MR note for ``title_keyword_matched`` skips (#447 Part 3)."""

from __future__ import annotations

import hashlib
import logging
from typing import Protocol
from uuid import UUID

from app.modules.reviews.application.check_runs import failure_reason

_LOGGER = logging.getLogger(__name__)


class GitLabSkipNoteGateway(Protocol):
    async def notify_title_keyword_skip(self, run_id: UUID) -> None: ...


def gitlab_skip_note_marker(keyword: str) -> str:
    """Stable idempotency marker per MR and case-folded keyword from repo settings."""
    digest = hashlib.sha256(keyword.casefold().encode("utf-8")).hexdigest()[:16]
    return f"<!-- ai-review-skip:title_keyword_matched:{digest} -->"


def gitlab_skip_note_body(keyword: str) -> str:
    """Body built solely from the configured keyword, never the untrusted MR title."""
    return (
        f"{failure_reason('title_keyword_matched', keyword)}\n\n{gitlab_skip_note_marker(keyword)}"
    )


async def notify_gitlab_skip_note(gateway: GitLabSkipNoteGateway | None, run_id: UUID) -> None:
    """Provider note failure must never alter the persisted Run state."""
    if gateway is None:
        return
    try:
        await gateway.notify_title_keyword_skip(run_id)
    except Exception:
        _LOGGER.exception("GitLab skip note publication failed for run %s", run_id)
