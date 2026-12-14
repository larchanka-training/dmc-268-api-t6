"""Shared PR-level size, file-count, and run-rate limits (INC §7.2, §7.3, §7.5; #314 Part 2).

Every limit lives here as a single source of truth so diff ingestion, snapshot storage,
context building, and RunGuard T5 never drift apart.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta

from app.modules.reviews.application.run_failures import RunFailure

# L3 summary-only threshold for counted allowed diff lines (INC §7.2, §7.5.2).
MAX_DIFF_LINES = 3_000

# L2 provider file-count caps per pull/merge request (INC §7.2, §7.5.1).
MAX_GITHUB_PR_FILES = 3_000
MAX_BITBUCKET_PR_FILES = 200
MAX_GITLAB_PR_FILES = 200

# L2 raw PR diff DoS caps checked incrementally before StoreDiffSnapshot (INC §7.5.2).
MAX_PR_DIFF_LINES = 100_000
MAX_PR_DIFF_PATCH_BYTES = 20 * 1024 * 1024  # 20 MiB UTF-8 patch bytes.

# L5 RunGuard T5 sliding-window run frequency limits (INC §7.3.1).
RATE_LIMITED_TRIGGERS = frozenset({"webhook", "manual"})
RATE_LIMIT_PR_5M = 3
RATE_LIMIT_PR_5M_WINDOW = timedelta(minutes=5)
RATE_LIMIT_PR_1H = 10
RATE_LIMIT_PR_1H_WINDOW = timedelta(hours=1)
RATE_LIMIT_REPO_1H = 30
RATE_LIMIT_REPO_1H_WINDOW = timedelta(hours=1)
RATE_LIMIT_REPO_24H = 100
RATE_LIMIT_REPO_24H_WINDOW = timedelta(hours=24)
RATE_LIMIT_WORKSPACE_1H = 120
RATE_LIMIT_WORKSPACE_1H_WINDOW = timedelta(hours=1)
RATE_LIMIT_WORKSPACE_24H = 500
RATE_LIMIT_WORKSPACE_24H_WINDOW = timedelta(hours=24)


class PrDiffSizeAccumulator:
    """Incremental L2 PR diff DoS guard (INC §7.5.2): stops pagination before OOM.

    Sums raw ``changes`` and UTF-8 byte lengths of ``patch`` across every PR file before
    ``review-ignore`` or per-file omission classification.
    """

    def __init__(self) -> None:
        self.total_lines = 0
        self.total_patch_bytes = 0

    def add(self, *, changes: int, patch: str | None) -> None:
        self.total_lines += changes
        if patch:
            self.total_patch_bytes += len(patch.encode("utf-8"))
        if self.total_lines > MAX_PR_DIFF_LINES or self.total_patch_bytes > MAX_PR_DIFF_PATCH_BYTES:
            raise RunFailure(
                "pr_diff_too_large",
                "PR diff exceeds the ingestion size limit "
                f"({self.total_lines} lines, {self.total_patch_bytes} patch bytes)",
            )


@dataclass(frozen=True)
class RateLimitWindowCounts:
    """Started webhook/manual run counts across the six T5 sliding windows (INC §7.3.1)."""

    pr_5m: int = 0
    pr_1h: int = 0
    repo_1h: int = 0
    repo_24h: int = 0
    ws_1h: int = 0
    ws_24h: int = 0


def is_rate_limited_trigger(trigger: str) -> bool:
    """Only ``webhook`` and ``manual`` runs enter T5 sliding-window rate limiting."""
    return trigger in RATE_LIMITED_TRIGGERS


def rate_limit_exceeded(counts: RateLimitWindowCounts) -> bool:
    """Return True when any of the six T5 sliding windows has reached its cap."""
    return (
        counts.pr_5m >= RATE_LIMIT_PR_5M
        or counts.pr_1h >= RATE_LIMIT_PR_1H
        or counts.repo_1h >= RATE_LIMIT_REPO_1H
        or counts.repo_24h >= RATE_LIMIT_REPO_24H
        or counts.ws_1h >= RATE_LIMIT_WORKSPACE_1H
        or counts.ws_24h >= RATE_LIMIT_WORKSPACE_24H
    )
