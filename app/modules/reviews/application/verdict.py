"""Verdict, severity counts and findings hash of one Run (docs/PIPELINE_SPEC.md §11, §12)."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from hashlib import sha256
from typing import Literal
from uuid import UUID, uuid5

type Verdict = Literal["blocking", "attention", "clean"]
type ReviewEvent = Literal["COMMENT", "REQUEST_CHANGES", "APPROVE"]
type SeverityThresholdValue = Literal["all", "warning", "critical"]

SEVERITIES = ("critical", "high", "medium", "low", "info")
# The lowest published severity group of a repository threshold (PIPELINE_SPEC §9, §11).
PUBLISHED_SEVERITIES: Mapping[SeverityThresholdValue, frozenset[str]] = {
    "all": frozenset(SEVERITIES),
    "warning": frozenset(("critical", "high", "medium", "low")),
    "critical": frozenset(("critical", "high")),
}


@dataclass(frozen=True)
class HashedFinding:
    """The published content of one finding with ``drop_reason IS NULL``."""

    path: str
    line_start: int
    line_end: int | None
    severity: str
    category: str
    title: str
    body: str
    suggestion: str | None
    inline: bool
    # Part of the published comment text (#465); see ``findings_hash`` for a finding without one.
    rule_link: str | None = None


def severity_counts(severities: Iterable[str]) -> dict[str, int]:
    counts = dict.fromkeys(SEVERITIES, 0)
    for severity in severities:
        counts[severity] += 1
    return counts


def severity_count_phrase(counts: Mapping[str, int]) -> str:
    """``critical: N, high: N, medium: N, low: N, info: N`` for the body and check-run."""
    return ", ".join(f"{name}: {counts.get(name, 0)}" for name in SEVERITIES)


def verdict(severities: Iterable[str]) -> Verdict:
    counts = severity_counts(severities)
    if counts["critical"] or counts["high"]:
        return "blocking"
    if counts["medium"] or counts["low"]:
        return "attention"
    return "clean"


def coverage_verdict(severities: Iterable[str], coverage_status: str | None) -> Verdict | None:
    """Retain supported risk verdicts; clean additionally requires complete coverage."""
    result = verdict(severities)
    return None if result == "clean" and coverage_status != "complete" else result


def review_event(repository_review_event: str, run_verdict: Verdict | None) -> str:
    """Select GitHub review event from repository setting and verified verdict (#463).

    - ``COMMENT``: always ``COMMENT``.
    - ``REQUEST_CHANGES``: ``REQUEST_CHANGES`` on ``blocking``, else ``COMMENT``.
    - ``APPROVE``: ``APPROVE`` on ``clean`` (complete coverage), ``REQUEST_CHANGES`` on
      ``blocking``, else ``COMMENT`` (``attention`` or incomplete/null verdict).
    """
    setting = repository_review_event.upper()
    if setting in {"REQUEST_CHANGES", "APPROVE"} and run_verdict == "blocking":
        return "REQUEST_CHANGES"
    if setting == "APPROVE" and run_verdict == "clean":
        return "APPROVE"
    return "COMMENT"


def findings_hash(findings: Iterable[HashedFinding]) -> str:
    """SHA-256 of the sorted findings, 64 lowercase hex characters (``comments.findings_hash``).

    A finding without a rule link hashes as it did before the field existed, so the pointer of
    a run already in ``publishing`` keeps matching its rows.
    """
    items = sorted(
        (_hashed_fields(item) for item in findings),
        key=lambda item: json.dumps(item, sort_keys=True, separators=(",", ":")),
    )
    return sha256(
        json.dumps(items, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


def _hashed_fields(item: HashedFinding) -> dict[str, object]:
    fields = asdict(item)
    if item.rule_link is None:
        del fields["rule_link"]
    return fields


def publish_message_id(run_id: UUID, head_sha: str, hash_: str) -> UUID:
    """Deterministic ``review.publish/v1`` ``message_id``: UUIDv5 of run, head and hash."""
    return uuid5(run_id, f"{head_sha}:{hash_}")
