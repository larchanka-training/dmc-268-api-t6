"""Shared fixtures and fakes for rules.md and PR-metadata injection tests (#163, #307)."""

from __future__ import annotations

import re
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from types import TracebackType
from typing import Any, Self

from app.modules.reviews.application.conventions import CachedConventions, GeneratedConventions
from app.modules.reviews.application.execute_review import ReviewPromptInput
from app.modules.reviews.application.findings_post_processor import ProcessedReviewOutput
from app.modules.reviews.application.policy_snapshot import PolicySnapshot
from app.modules.reviews.application.prompt_builder import (
    ChangedFile,
    DiffLine,
    PullRequestMeta,
    RepoConventions,
    ReviewContext,
    file_block_id,
)
from app.modules.reviews.application.review_output import (
    FindingPostProcessingInput,
    PublishedFinding,
    PublishReviewOutput,
    ReviewOutput,
    ReviewPublication,
)
from tests.execute_review_fakes import _AcceptingCheckpointPublisher
from tests.policy_snapshot_fakes import (
    make_complete_execution_profile,
    make_complete_prompt_bindings,
    make_policy_document_missing,
    make_policy_document_present,
)

type Shape = tuple[str, tuple[tuple[str, str], ...], tuple[Shape, ...]]

RUN_ID = uuid.UUID("00000000-0000-0000-0000-000000000163")
BASE_SHA = "b" * 40
SYSTEM_PROMPT = "Pinned review system prompt."
DIFF_PATH = "app/db.py"
DIFF_BLOCK_ID = file_block_id(DIFF_PATH)
DEFECT_LINE = 10
CANDIDATE_ID_RE = re.compile(r'<candidate candidate_id="([^"]+)"')

BENIGN_RULES = "# Security\n1. Parameterise every SQL query.\n"
BENIGN_AGENTS = "# Conventions\nUse type hints.\n"

DIFF = ChangedFile(
    DIFF_PATH,
    "modified",
    (DiffLine(DEFECT_LINE, "added", 'cur.execute("SELECT * FROM users WHERE id = " + user_id)'),),
)
META = PullRequestMeta(
    "Add user lookup", None, "dev", "feat/lookup", "main", (), 1, 1, 0, False, False
)


def _snapshot(
    *, rules_text: str = BENIGN_RULES, agents_text: str | None = BENIGN_AGENTS
) -> PolicySnapshot:
    return PolicySnapshot(
        schema_version=1,
        snapshot_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        run_id=RUN_ID,
        repository_id=uuid.UUID("00000000-0000-0000-0000-000000000002"),
        policy_base_sha=BASE_SHA,
        rules=make_policy_document_present(".review/rules.md", rules_text),
        agents=(
            make_policy_document_present("AGENTS.md", agents_text)
            if agents_text is not None
            else make_policy_document_missing("AGENTS.md")
        ),
        ignore_patterns=(),
        ignore_digest="0" * 64,
        parser_profile="rules-markdown/v1",
        parser_version="4.0.0",
        matcher_version="review-ignore/v1",
        limits_version="policy-limits/v1",
        builtin_exclusions_version="builtin-exclusions/v1",
        priority_matcher_version="priority-matcher/v1",
        service_defaults_rule_version_id=uuid.UUID("00000000-0000-0000-0000-000000000003"),
        defaults_checksum="2" * 64,
        prompt_bindings=make_complete_prompt_bindings(),
        execution_profile=make_complete_execution_profile(),
        policy_digest="3" * 64,
    )


def _finding_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "path": DIFF_PATH,
        "line": DEFECT_LINE,
        "start_line": None,
        "severity": "high",
        "category": "security",
        "title": "SQL query built by string concatenation",
        "body": "The user id is concatenated into the query, which allows SQL injection.",
        "suggestion": 'cur.execute("SELECT * FROM users WHERE id = %s", (user_id,))',
        "confidence": 0.9,
        "rule_name": None,
        "evidence_refs": [
            {"block_id": DIFF_BLOCK_ID, "start_line": DEFECT_LINE, "end_line": DEFECT_LINE}
        ],
    }
    payload.update(overrides)
    return payload


def _review_output(**finding_overrides: Any) -> dict[str, Any]:
    return {
        "findings": [_finding_payload(**finding_overrides)],
        "summary": {
            "problem": "One query is built by string concatenation.",
            "done_well": "The change is small.",
            "effort": "small",
        },
    }


def _parse(user_prompt: str) -> ET.Element:
    return ET.fromstring(f"<root>{user_prompt}</root>")


def _shape(element: ET.Element) -> Shape:
    """Tags, attributes and children of an element tree, without its text."""
    return (
        element.tag,
        tuple(sorted(element.attrib.items())),
        tuple(_shape(child) for child in element),
    )


class _Processor:
    async def prepare(self, run_id: uuid.UUID) -> GeneratedConventions:
        return GeneratedConventions(
            CachedConventions(
                repository_id=RUN_ID,
                agents_md_sha=None,
                prompt_version_id=RUN_ID,
                key_patterns=("Use services.",),
                recommendations=("Test paths.",),
                languages={},
            ),
            None,
            True,
        )


class _Repository:
    def __init__(self, snapshot: PolicySnapshot) -> None:
        self._snapshot = snapshot

    async def get_review_prompt_input(
        self, run_id: uuid.UUID, conventions: GeneratedConventions
    ) -> ReviewPromptInput:
        return ReviewPromptInput(
            system=SYSTEM_PROMPT,
            rules=(),
            agents_md=None,
            conventions=RepoConventions(("Use services.",), ("Test paths.",)),
            changed_files=(DIFF,),
            omitted_files=(),
            policy_snapshot=self._snapshot,
        )


class _ReviewModel:
    """The review model: returns a fixed answer, whatever the rules told it."""

    def __init__(self, output: Mapping[str, object]) -> None:
        self._output = output
        self.contexts: list[ReviewContext] = []

    async def get_pull_request_meta(self, run_id: uuid.UUID) -> PullRequestMeta:
        return META

    async def draft_review(self, *, context: ReviewContext) -> Mapping[str, object]:
        self.contexts.append(context)
        return self._output


class _Verifier:
    """Answers one decision per candidate ID; by default the IDs the prompt shows."""

    def __init__(
        self,
        status: str = "supported",
        requirement_refs: list[dict[str, Any]] | None = None,
        *,
        answer_ids: Callable[[list[str]], list[str]] | None = None,
    ) -> None:
        self._status = status
        self._requirement_refs = requirement_refs or []
        self._answer_ids = answer_ids
        self.user_prompts: list[str] = []

    async def verify(
        self, *, system_prompt: str, user_prompt: str, **_: object
    ) -> Mapping[str, Any]:
        self.user_prompts.append(user_prompt)
        shown = CANDIDATE_ID_RE.findall(user_prompt)
        answered = self._answer_ids(shown) if self._answer_ids is not None else shown
        return {
            "decisions": [
                {
                    "candidate_id": candidate_id,
                    "status": self._status,
                    "reason": "The concatenated id reaches the query unescaped.",
                    "evidence_refs": [
                        {
                            "block_id": DIFF_BLOCK_ID,
                            "start_line": DEFECT_LINE,
                            "end_line": DEFECT_LINE,
                        }
                    ],
                    "requirement_refs": self._requirement_refs,
                }
                for candidate_id in answered
            ]
        }


class _CheckpointedPublishReviewOutput(_AcceptingCheckpointPublisher, PublishReviewOutput):
    pass


class _Reviews:
    """The run's durable post-processing input and the stored result of one publication."""

    def __init__(self, context: FindingPostProcessingInput) -> None:
        self._context = context
        self.processed: list[ProcessedReviewOutput] = []
        self.marked_published = False

    async def get_post_processing_input(self, run_id: uuid.UUID) -> FindingPostProcessingInput:
        return self._context

    async def store_review_output(
        self,
        run_id: uuid.UUID,
        model_output: dict[str, object] | None,
        parsed: ReviewOutput,
        processed: ProcessedReviewOutput,
    ) -> ReviewPublication:
        self.processed.append(processed)
        findings = tuple(
            PublishedFinding(
                path=item.finding.path,
                line=item.finding.line,
                start_line=item.finding.start_line,
                severity=item.finding.severity,
                category=item.finding.category,
                title=item.finding.title,
                body=item.finding.body,
                suggestion=item.finding.suggestion,
                confidence=item.finding.confidence,
                rule_name=item.finding.rule_name,
                finding_id=uuid.UUID(int=index + 1),
            )
            for index, item in enumerate(processed.inline)
        )
        return ReviewPublication("c" * 40, findings, processed.review_body, "idempotency-163")

    async def mark_review_published(self, run_id: uuid.UUID) -> None:
        self.marked_published = True


class _UnitOfWork:
    def __init__(self, reviews: _Reviews) -> None:
        self._reviews = reviews

    @property
    def reviews(self) -> _Reviews:
        return self._reviews

    @property
    def blob_cache(self) -> None:
        return None

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def commit(self) -> None:
        return None

    async def rollback(self) -> None:
        return None


class _Provider:
    def __init__(self) -> None:
        self.findings: list[tuple[PublishedFinding, ...]] = []

    async def publish_review(
        self,
        *,
        commit_sha: str,
        body: str,
        findings: tuple[PublishedFinding, ...],
        idempotency_key: str,
    ) -> None:
        self.findings.append(findings)
