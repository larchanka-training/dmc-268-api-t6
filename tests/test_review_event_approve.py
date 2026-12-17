"""Unit and schema tests for repository ``reviewEvent=APPROVE`` (#463)."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import UUID

import pytest
from jsonschema import Draft202012Validator

from app.modules.reviews.application.queue_messages import ReviewPublishPointer
from app.modules.reviews.application.verdict import Verdict, coverage_verdict, review_event
from app.modules.reviews.infrastructure.amqp_messages import ReviewPublishMessage
from app.modules.reviews.infrastructure.publication_plan import SavedPublicationPlan

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("setting", "verdict", "expected"),
    [
        # AC1: repositories without APPROVE keep COMMENT / REQUEST_CHANGES behavior.
        ("COMMENT", "blocking", "COMMENT"),
        ("COMMENT", "attention", "COMMENT"),
        ("COMMENT", "clean", "COMMENT"),
        ("COMMENT", None, "COMMENT"),
        ("REQUEST_CHANGES", "blocking", "REQUEST_CHANGES"),
        ("REQUEST_CHANGES", "attention", "COMMENT"),
        ("REQUEST_CHANGES", "clean", "COMMENT"),
        ("REQUEST_CHANGES", None, "COMMENT"),
        # AC2 & AC3: APPROVE repository uses clean complete -> APPROVE, blocking -> REQUEST_CHANGES,
        # attention / incomplete (None) -> COMMENT.
        ("APPROVE", "blocking", "REQUEST_CHANGES"),
        ("APPROVE", "attention", "COMMENT"),
        ("APPROVE", "clean", "APPROVE"),
        ("APPROVE", None, "COMMENT"),
        ("approve", "clean", "APPROVE"),
        ("approve", "blocking", "REQUEST_CHANGES"),
    ],
)
def test_review_event_selection_across_settings_and_verdicts(
    setting: str, verdict: Verdict | None, expected: str
) -> None:
    assert review_event(setting, verdict) == expected


@pytest.mark.parametrize(
    ("coverage_status", "expected_verdict", "expected_event"),
    [
        ("complete", "clean", "APPROVE"),
        ("partial", None, "COMMENT"),
        ("none", None, "COMMENT"),
        (None, None, "COMMENT"),
    ],
)
def test_clean_without_complete_coverage_never_approves(
    coverage_status: str | None,
    expected_verdict: Verdict | None,
    expected_event: str,
) -> None:
    resolved = coverage_verdict(["info"], coverage_status)
    assert resolved == expected_verdict
    assert review_event("APPROVE", resolved) == expected_event


def test_review_publish_contracts_and_plan_accept_approve() -> None:
    run_id = UUID("00000000-0000-0000-0000-000000000463")
    head_sha = "a" * 40
    findings_hash = "b" * 64
    pointer = ReviewPublishPointer(
        run_id=run_id,
        head_sha=head_sha,
        findings_hash=findings_hash,
        review_event="APPROVE",
    )
    wire = ReviewPublishMessage.from_pointer(pointer).wire()
    schema = json.loads(
        (REPO_ROOT / "contracts" / "schemas" / "review.publish.v1.schema.json").read_text(
            encoding="utf-8"
        )
    )
    Draft202012Validator(schema).validate(wire)
    assert ReviewPublishMessage.model_validate(wire).to_pointer() == pointer

    plan = SavedPublicationPlan.from_json(
        {
            "head_sha": head_sha,
            "idempotency_key": "key-463",
            "review_event": "APPROVE",
            "findings_hash": findings_hash,
            "review_body": "Clean review",
            "finding_ids": [],
            "findings": [],
        }
    )
    assert plan.review_event == "APPROVE"
