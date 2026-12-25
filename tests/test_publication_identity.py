"""Immutable publication payload equality is independent of live credential availability."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest

from app.modules.reviews.application.process_run import RunVcsInput
from app.modules.reviews.application.publish_run_review import (
    PublicationIdentity,
    PublishContext,
    publication_matches,
)
from app.modules.reviews.application.review_output import (
    PublishedFinding,
    VerifiedReviewOutput,
)
from app.modules.reviews.application.store_review_output import StoreReviewOutput
from app.modules.reviews.application.vcs_diff import PullRequestLocator
from tests.clean_without_text_fakes import RUN_ID, Queue, Repository, Uow, answer, finding
from tests.run_coverage_fakes import code_snapshot, coverage
from tests.verifier_pipeline_fakes import NullSuggestionParser


def context() -> PublishContext:
    return PublishContext(
        run_id=UUID(int=1),
        state="publishing",
        cancel_requested=False,
        head_sha="a" * 40,
        pr_head_sha="a" * 40,
        pr_open=True,
        origin_active=False,
        installation_id=None,
        repository_full_name="group/project",
        pr_number=12,
        review_body="review",
        findings=(),
        findings_hash="hash",
        provider="gitlab",
        project_id=17,
        publication_identity=PublicationIdentity(
            UUID(int=2), UUID(int=3), 71, "gitlab", UUID(int=4), UUID(int=5), "b" * 40
        ),
    )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("run_id", UUID(int=99)),
        ("head_sha", "c" * 40),
        ("findings_hash", "different"),
        ("review_event", "REQUEST_CHANGES"),
        ("review_body", "changed"),
        (
            "findings",
            (
                PublishedFinding(
                    path="a.py",
                    line=1,
                    start_line=None,
                    severity="high",
                    category="correctness",
                    title="Bug",
                    body="Fix",
                    suggestion=None,
                    confidence=0.9,
                    rule_name=None,
                    finding_id=UUID(int=77),
                ),
            ),
        ),
        ("provider", "github"),
        ("repository_full_name", "group/other"),
        ("pr_number", 13),
        ("project_id", 18),
    ],
)
def test_each_immutable_payload_pin_rejects_publication(field: str, value: Any) -> None:
    expected = context()
    assert publication_matches(expected, expected)
    assert not publication_matches(expected, replace(expected, **{field: value}))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("origin_provider_installation_id", UUID(int=99)),
        ("origin_workspace_id", UUID(int=99)),
        ("origin_installation_external_id", 72),
        ("origin_provider", "github"),
        ("repository_id", UUID(int=99)),
        ("code_change_id", UUID(int=99)),
        ("base_sha", "c" * 40),
    ],
)
def test_each_raw_publication_identity_pin_rejects_publication(field: str, value: Any) -> None:
    expected = context()
    assert expected.publication_identity is not None
    changed = replace(expected.publication_identity, **{field: value})
    assert not publication_matches(expected, replace(expected, publication_identity=changed))


def test_credential_availability_is_outside_immutable_payload_equality() -> None:
    inactive = context()
    active = replace(
        inactive,
        origin_active=True,
        installation_id=71,
        workspace_id=UUID(int=3),
        vcs_input=RunVcsInput(
            UUID(int=5),
            UUID(int=4),
            "a" * 40,
            "b" * 40,
            PullRequestLocator(71, "group/project", 12, "gitlab", UUID(int=2), 17),
        ),
    )
    assert publication_matches(active, inactive)
    assert publication_matches(inactive, active)
    assert not publication_matches(active, replace(active, installation_id=72))
    assert not publication_matches(inactive, replace(inactive, workspace_id=UUID(int=3)))


def test_active_bitbucket_publication_pins_repository_uuid_in_vcs_route() -> None:
    inactive = context()
    assert inactive.publication_identity is not None
    active = replace(
        inactive,
        provider="bitbucket",
        publication_identity=replace(inactive.publication_identity, origin_provider="bitbucket"),
        origin_active=True,
        installation_id=71,
        workspace_id=UUID(int=3),
        vcs_input=RunVcsInput(
            UUID(int=5),
            UUID(int=4),
            "a" * 40,
            "b" * 40,
            PullRequestLocator(71, "group/project", 12, "bitbucket", UUID(int=2), 17, UUID(int=6)),
        ),
    )
    assert publication_matches(active, active)
    assert active.vcs_input is not None
    changed_route = replace(
        active.vcs_input,
        locator=replace(active.vcs_input.locator, repository_uuid=UUID(int=7)),
    )
    assert not publication_matches(active, replace(active, vcs_input=changed_route))


def test_findings_hash_is_independent_of_review_body_variations() -> None:
    """Overflow markers, run URLs and body text must not alter findings_hash (#390 Part 3)."""
    shared_findings = [
        {
            **finding("src/app.py", severity="medium"),
            "line": 99,
            "title": f"Unchecked condition {idx}",
            "body": f"Detail #{idx}: " + ("explain edge case " * 18),
        }
        for idx in range(8)
    ]

    def finalize_with(
        *, change_summary: tuple[str, ...], run_url: str | None
    ) -> tuple[Repository, Queue]:
        repo = Repository(coverage([code_snapshot()]))
        committed: list[str] = []
        queue = Queue(committed)
        payload = {**answer(), "findings": [dict(item) for item in shared_findings]}
        verified = VerifiedReviewOutput(payload, change_summary=change_summary)
        store = StoreReviewOutput(
            lambda: Uow(repo, committed),
            queue,
            worker_id="worker",
            expected_attempt=1,
            run_url=lambda _: run_url,
            parser=NullSuggestionParser(),
        )
        assert asyncio.run(store.execute(RUN_ID, verified)) is True
        return repo, queue

    long_change_summary = (
        "First module summary: " + ("detail " * 55),
        "Second module summary: " + ("detail " * 55),
        "Third module summary: " + ("detail " * 55),
    )
    repo_plain, queue_plain = finalize_with(change_summary=(), run_url=None)
    repo_overflow, queue_overflow = finalize_with(change_summary=long_change_summary, run_url=None)
    url = "https://portal.example/runs/00000000-0000-0000-0000-0000000000d5"
    repo_with_url, queue_with_url = finalize_with(change_summary=long_change_summary, run_url=url)

    assert len({repo_plain.body, repo_overflow.body, repo_with_url.body}) == 3
    assert repo_plain.response["omitted_body_only_count"] == 0
    assert "**Ещё " not in repo_plain.body
    assert repo_overflow.response["omitted_body_only_count"] > 0
    assert "**Ещё " in repo_overflow.body
    assert repo_with_url.response["omitted_body_only_count"] > 0
    assert url in repo_with_url.body

    hashes = {
        repo_plain.response["findings_hash"],
        repo_overflow.response["findings_hash"],
        repo_with_url.response["findings_hash"],
        queue_plain.pointers[0].findings_hash,
        queue_overflow.pointers[0].findings_hash,
        queue_with_url.pointers[0].findings_hash,
    }
    assert len(hashes) == 1
