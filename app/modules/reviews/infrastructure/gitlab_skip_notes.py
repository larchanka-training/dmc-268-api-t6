"""Installed GitLab publisher for ``title_keyword_matched`` MR skip notes (#447 Part 3)."""

from __future__ import annotations

from collections.abc import Callable
from types import TracebackType
from typing import Protocol, Self
from uuid import UUID

from app.modules.reviews.application.publish_run_review import PublishContext
from app.modules.reviews.application.run_failures import RunCancelled
from app.modules.reviews.infrastructure.gitlab_publication_resources import (
    GitLabInstalledPublicationResources,
)


class _SkipNoteStore(Protocol):
    async def publish_context(self, run_id: UUID) -> PublishContext | None: ...

    async def run_skip_keyword(self, run_id: UUID) -> str | None: ...

    async def provider_origin_active(self, run_id: UUID) -> bool: ...


class _SkipNoteUnitOfWork(Protocol):
    @property
    def runs(self) -> _SkipNoteStore: ...

    async def __aenter__(self) -> Self: ...

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...


class SqlAlchemyGitLabSkipNotePublisher:
    """Posts at most one note per MR and configured keyword outside DB transactions."""

    def __init__(
        self,
        *,
        uow_factory: Callable[[], _SkipNoteUnitOfWork],
        publications: GitLabInstalledPublicationResources,
    ) -> None:
        self._uow_factory = uow_factory
        self._publications = publications

    async def notify_title_keyword_skip(self, run_id: UUID) -> None:
        async with self._uow_factory() as uow:
            context = await uow.runs.publish_context(run_id)
            keyword = await uow.runs.run_skip_keyword(run_id)
        if not _eligible(context, keyword):
            return
        assert context is not None and keyword is not None
        assert context.project_id is not None

        async def checkpoint() -> None:
            async with self._uow_factory() as uow:
                active = await uow.runs.provider_origin_active(run_id)
            if not active:
                raise RunCancelled("installation_unavailable")

        async with self._publications.open(context, checkpoint=checkpoint) as gateway:
            await gateway.post_skip_note(
                project_id=context.project_id,
                pr_number=context.pr_number,
                head_sha=context.head_sha,
                keyword=keyword,
            )


def _eligible(context: PublishContext | None, keyword: str | None) -> bool:
    return (
        context is not None
        and bool(keyword)
        and context.provider == "gitlab"
        and context.state == "skipped"
        and context.origin_active
        and context.pr_open
        and context.head_sha == context.pr_head_sha
        and context.project_id is not None
    )
