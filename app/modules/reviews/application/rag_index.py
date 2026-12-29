"""The RAG index a review opens before it builds its context (#144, ADR 0001 §6.1)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from app.common.application.unit_of_work import UnitOfWork
from app.modules.code_index.domain.rag_index import RagIndex

# The pinned review prompts, as `(key, version)`, that have a retrieved section (M6). A run
# pinned to another version records a usable index as `not_ready` / `prompt_version`. There
# is no v6: its A/B drafts (#399) keep the number. There is no v9: #362 kept the number
# and ships as v11. v10 keeps v8's section (#498); v11 keeps v10's (#362).
RETRIEVED_PROMPT_VERSIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("review.system", "v5"),
        ("review.system", "v7"),
        ("review.system", "v8"),
        ("review.system", "v10"),
        ("review.system", "v11"),
    }
)


def has_retrieved_section(review_system_key: str, review_system_version: str) -> bool:
    """Whether the pinned review prompt of a run shows retrieved blocks."""
    return (review_system_key, review_system_version) in RETRIEVED_PROMPT_VERSIONS


# The pinned review prompts, as `(key, version)`, whose retrieved blocks show every comment
# as a marker (#498): text in a comment of unchanged code never reaches the model. v5 keeps
# the blocks as they are; v8 (#318) is v7 in fewer tokens, and v10 (#498) keeps its markers.
# v11 (#362) keeps v10's markers.
COMMENT_FREE_PROMPT_VERSIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("review.system", "v7"),
        ("review.system", "v8"),
        ("review.system", "v10"),
        ("review.system", "v11"),
    }
)


def hides_retrieved_comments(review_system_key: str, review_system_version: str) -> bool:
    """Whether the retrieved blocks of a run pinned to this review prompt hide comments."""
    return (review_system_key, review_system_version) in COMMENT_FREE_PROMPT_VERSIONS


# The pinned review prompts whose retrieved blocks show every bare string, a docstring or a
# directive, as a marker (#498): text in unchanged code never reaches the model as a string
# either. v10 names the marker; v11 keeps that sentence. An older prompt would meet a marker
# it was never told about.
STRING_FREE_PROMPT_VERSIONS: frozenset[tuple[str, str]] = frozenset(
    {("review.system", "v10"), ("review.system", "v11")}
)


def hides_retrieved_strings(review_system_key: str, review_system_version: str) -> bool:
    """Whether the retrieved blocks of a run pinned to this review prompt hide bare strings."""
    return (review_system_key, review_system_version) in STRING_FREE_PROMPT_VERSIONS


@dataclass(frozen=True)
class RagReadiness:
    """The index as the review found it; ``index`` is None when RAG is not in effect.

    ``default_head_sha`` is the index target, the default-branch head it is built for.
    """

    enabled: bool
    index: RagIndex | None = None
    default_head_sha: str | None = None


class ReviewIndexAccess(Protocol):
    """Works in the caller's transaction: flushes, never commits, and sets a
    transaction-local `lock_timeout` in it."""

    async def open_for_review(self, repository_id: UUID) -> RagReadiness:
        """Read the index of a repository for a review, requesting a build or extending
        its use when the index needs it; never waits for a build."""
        ...


class ReviewIndexUnitOfWork(UnitOfWork, Protocol):
    @property
    def review_index(self) -> ReviewIndexAccess: ...


type ReviewIndexUowFactory = Callable[[], ReviewIndexUnitOfWork]


class OpenReviewIndex:
    def __init__(self, uow_factory: ReviewIndexUowFactory) -> None:
        self._uow_factory = uow_factory

    async def execute(self, repository_id: UUID) -> RagReadiness:
        async with self._uow_factory() as uow:
            readiness = await uow.review_index.open_for_review(repository_id)
            await uow.commit()
            return readiness
