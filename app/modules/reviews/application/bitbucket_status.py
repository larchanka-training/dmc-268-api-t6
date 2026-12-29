"""One deterministic Bitbucket build status for a pull-request head."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass
from typing import Literal, Protocol
from uuid import UUID

from app.modules.integrations.bitbucket.application.request_credentials import BoundBitbucketTarget

BitbucketBuildState = Literal["INPROGRESS", "SUCCESSFUL", "STOPPED"]
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class BitbucketStatusSnapshot:
    run_id: UUID
    target: BoundBitbucketTarget
    pr_number: int
    head_sha: str
    source_branch: str
    state: str
    run_order: int | None = None
    coverage_status: str | None = None
    target_branch: str | None = None
    error_code: str | None = None
    error_message: str | None = None


class BitbucketStatusGateway(Protocol):
    async def upsert(self, run_id: UUID, run_url: str | None) -> None: ...


async def update_bitbucket_status(
    gateway: BitbucketStatusGateway | None, run_id: UUID, run_url: str | None
) -> None:
    """Provider status failure does not change the persisted Run state."""
    if gateway is None:
        return
    try:
        await gateway.upsert(run_id, run_url)
    except Exception:
        _LOGGER.exception("Bitbucket status update failed for run %s", run_id)


_VALID_STATES = frozenset(
    {"queued", "running", "publishing", "succeeded", "failed", "cancelled", "skipped"}
)
_HEX_CHARS = frozenset("0123456789abcdef")
_STOPPED_DESCRIPTIONS = {
    "failed": "AI review did not complete",
    "cancelled": "AI review cancelled",
    "skipped": "AI review skipped",
}


def _is_sha40(value: str) -> bool:
    return len(value) == 40 and all(char in _HEX_CHARS for char in value)


def _validate_status_inputs(
    *,
    workspace_id: UUID,
    repository_uuid: UUID,
    pr_number: int,
    head_sha: str,
    source_branch: str,
    run_url: str,
    state: str,
) -> None:
    checks = (
        type(workspace_id) is UUID,
        type(repository_uuid) is UUID,
        type(pr_number) is int and pr_number > 0,
        _is_sha40(head_sha),
        bool(source_branch) and len(source_branch) <= 255,
        run_url.startswith("https://"),
        state in _VALID_STATES,
    )
    if not all(checks):
        raise ValueError("invalid Bitbucket build status")


def _stopped_description(
    state: str,
    error_code: str | None,
    error_message: str | None,
) -> str:
    if state == "skipped" and error_code == "title_keyword_matched" and error_message:
        return f"AI review skipped: title keyword {error_message}"
    return _STOPPED_DESCRIPTIONS[state]


def _status_presentation(
    state: str,
    coverage_status: str | None,
    error_code: str | None,
    error_message: str | None,
) -> tuple[BitbucketBuildState, str]:
    if state in {"queued", "running", "publishing"}:
        return "INPROGRESS", "AI review running"
    if state == "succeeded":
        if coverage_status == "none":
            return "SUCCESSFUL", "AI review: nothing reviewable"
        if coverage_status == "partial":
            return "SUCCESSFUL", "AI review incomplete"
        return "SUCCESSFUL", "AI review complete"
    # The review reports failures without failing the repository's merge check.
    return "STOPPED", _stopped_description(state, error_code, error_message)


def bitbucket_status_payload(
    *,
    workspace_id: UUID,
    repository_uuid: UUID,
    pr_number: int,
    head_sha: str,
    source_branch: str,
    run_url: str,
    state: str,
    coverage_status: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
) -> dict[str, str]:
    """A rerun on the same PR/head overwrites the previous status key."""
    _validate_status_inputs(
        workspace_id=workspace_id,
        repository_uuid=repository_uuid,
        pr_number=pr_number,
        head_sha=head_sha,
        source_branch=source_branch,
        run_url=run_url,
        state=state,
    )
    digest = hashlib.sha256(
        f"{workspace_id}:{repository_uuid}:{pr_number}:{head_sha}".encode()
    ).hexdigest()
    remote_state, description = _status_presentation(
        state, coverage_status, error_code, error_message
    )
    return {
        "key": f"AI-REVIEW-{digest[:30]}",
        "state": remote_state,
        "name": "AI Code Reviewer",
        "description": description,
        "url": run_url,
        "refname": source_branch,
    }
