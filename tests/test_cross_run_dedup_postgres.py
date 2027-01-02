"""PostgreSQL integration test for cross-run dedup across two and three runs (#321 Part 1)."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.reviews.application.findings_post_processor import FindingsPostProcessor
from app.modules.reviews.application.queue_messages import ReviewPublishPointer
from app.modules.reviews.application.review_output import ReviewFinding, ReviewOutput, ReviewSummary
from app.modules.reviews.application.store_review_output import StoreReviewOutput, hashed_findings
from app.modules.reviews.application.verdict import findings_hash
from app.modules.reviews.infrastructure.models import Comment, FinalReviewResult, Finding
from app.modules.reviews.infrastructure.review_output_unit_of_work import (
    SqlAlchemyReviewOutputUnitOfWork,
)
from app.modules.reviews.infrastructure.run_lifecycle_store import SqlAlchemyRunLifecycleStore
from app.modules.reviews.infrastructure.run_repository import SqlAlchemyReviewOutputRepository
from tests.portal_postgres import PR_NEW, PR_OPEN, RUN_ATTEMPTED, Env
from tests.verifier_pipeline_fakes import NullSuggestionParser

pytest_plugins = ("tests.portal_postgres",)
pytestmark = pytest.mark.integration

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
_PATCH_RUN1 = "@@ -1,2 +1,3 @@\n def f():\n+    return eval(x)\n     return 1\n"
_PATCH_RUN2 = "@@ -1,2 +1,5 @@\n+# note\n+# note2\n def f():\n+    return eval(x)\n     return 1\n"


async def _seed_run(
    sessions: async_sessionmaker[AsyncSession],
    *,
    head_sha: str,
    patch: str,
    additions: int = 1,
    state: str = "running",
) -> UUID:
    run_id = uuid4()
    async with sessions.begin() as session:
        await session.execute(
            text(
                "INSERT INTO runs (id, code_change_id, origin_provider_installation_id, "
                "base_sha, head_sha, trigger, state, "
                "engine, rule_version_id, prompt_version_id, attempt, idempotency_key, "
                "available_at, created_at) "
                "SELECT :id, :pr, origin_provider_installation_id, base_sha, :sha, 'webhook', "
                ":state, engine, rule_version_id, "
                "prompt_version_id, 1, :key, :ts, :ts "
                "FROM runs WHERE id = :src"
            ),
            {
                "id": run_id,
                "pr": PR_OPEN,
                "sha": head_sha,
                "state": state,
                "key": f"dedup-{run_id.hex}",
                "ts": NOW,
                "src": RUN_ATTEMPTED,
            },
        )
        await session.execute(
            text(
                "INSERT INTO code_change_diffs "
                "(id, code_change_id, head_sha, run_id, filename, status, additions, deletions, "
                "patch, review_patch) "
                "VALUES (:did, :pr, :sha, :run_id, 'app/f.py', 'modified', "
                ":adds, 0, :patch, :patch)"
            ),
            {
                "did": uuid4(),
                "pr": PR_OPEN,
                "sha": head_sha,
                "run_id": run_id,
                "adds": additions,
                "patch": patch,
            },
        )
        await session.execute(
            text("UPDATE code_changes SET head_sha = :sha, state = 'open' WHERE id = :pr"),
            {"sha": head_sha, "pr": PR_OPEN},
        )
    return run_id


async def _finalize_and_publish(
    sessions: async_sessionmaker[AsyncSession],
    *,
    run_id: UUID,
    inline_line: int,
    review_id: int,
    comment_ids: tuple[int, ...],
    now: datetime,
) -> tuple[int, str, int]:
    """Run get_post_processing_input -> process -> finalize -> enter publishing -> T14."""
    async with sessions.begin() as session:
        repo = SqlAlchemyReviewOutputRepository(session)
        ctx = await repo.get_post_processing_input(run_id)
        assert ctx is not None
        output = ReviewOutput(
            findings=[
                ReviewFinding(
                    path="app/f.py",
                    line=inline_line,
                    start_line=None,
                    severity="high",
                    confidence=0.95,
                    category="security",
                    title="Unsafe eval",
                    body="Do not use eval.",
                    suggestion=None,
                    rule_name=None,
                ),
                ReviewFinding(
                    path="app/f.py",
                    line=inline_line,
                    start_line=None,
                    severity="medium",
                    confidence=0.3,
                    category="readability",
                    title="General readability issue",
                    body="Clarify helper.",
                    suggestion=None,
                    rule_name=None,
                ),
            ],
            summary=ReviewSummary(problem="Problem.", done_well="Done.", effort="medium"),
        )
        processed = (
            FindingsPostProcessor.from_default_patterns()
            .with_prior_receipts(
                inline=ctx.prior_inline_comments,
                body=ctx.prior_body_findings,
            )
            .process(
                output,
                diff_map=ctx.diff_map,
                checked_paths=ctx.checked_paths,
                rule_names=ctx.rule_names,
                repository_max_inline=ctx.repository_max_inline,
                severity_threshold=ctx.severity_threshold,
                coverage=ctx.coverage,
            )
        )
        digest = findings_hash(hashed_findings(processed))
        await repo.finalize_review(
            run_id,
            model_output=None,
            processed=processed,
            result={"findings_hash": digest},
            review_event="COMMENT",
            findings_hash=digest,
            verify_request=None,
            verify_response=None,
            started_at=now,
            duration_ms=10,
        )
        await repo.enter_publishing_from_final(run_id, lease_until=now + timedelta(minutes=5))
    async with sessions.begin() as session:
        store = SqlAlchemyRunLifecycleStore(session)
        final_state = await store.complete_publication(
            run_id,
            review_id=review_id,
            comment_ids=comment_ids,
            findings_hash=digest,
            now=now,
        )
        assert final_state == "succeeded"
    return len(processed.inline), processed.review_body, len(processed.suppressed)


def test_cross_run_dedup_suppresses_inline_and_body_duplicates_across_three_runs(
    portal_env: Env,
) -> None:
    """Run 2 & Run 3 post zero duplicate inline comments and omit repeated body-only findings."""

    async def scenario() -> None:
        engine = portal_env.engine()
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            r1 = await _seed_run(sessions, head_sha="1" * 40, patch=_PATCH_RUN1)
            inline_1, body_1, sup_1 = await _finalize_and_publish(
                sessions, run_id=r1, inline_line=2, review_id=101, comment_ids=(5001,), now=NOW
            )
            assert (inline_1, sup_1) == (1, 0)
            assert "General readability issue" in body_1

            r2 = await _seed_run(sessions, head_sha="2" * 40, patch=_PATCH_RUN2, additions=3)
            inline_2, body_2, sup_2 = await _finalize_and_publish(
                sessions,
                run_id=r2,
                inline_line=4,
                review_id=102,
                comment_ids=(),
                now=NOW + timedelta(minutes=1),
            )
            assert (inline_2, sup_2) == (0, 2)
            assert "General readability issue" not in body_2

            async with sessions() as session:
                comment = await session.scalar(
                    select(Comment).where(Comment.github_comment_id == 5001)
                )
                assert comment is not None
                assert comment.thread_status == "PERSISTING"
                assert comment.last_seen_run_id == r2
                r2_findings = (
                    await session.scalars(select(Finding).where(Finding.run_id == r2))
                ).all()
                assert {f.publication_action for f in r2_findings} == {"suppressed_duplicate"}
                assert all(f.published and f.drop_reason is None for f in r2_findings)

            # Run 3: suppressed body-only finding from Run 2 must NOT reappear ("every other run").
            r3 = await _seed_run(sessions, head_sha="3" * 40, patch=_PATCH_RUN2, additions=3)
            inline_3, body_3, sup_3 = await _finalize_and_publish(
                sessions,
                run_id=r3,
                inline_line=4,
                review_id=103,
                comment_ids=(),
                now=NOW + timedelta(minutes=2),
            )
            assert (inline_3, sup_3) == (0, 2)
            assert "General readability issue" not in body_3
            async with sessions() as session:
                report = await SqlAlchemyRunLifecycleStore(session).check_run_report(r3)
                assert report is not None
                assert (report.inline_count, report.body_count, report.suppressed_count) == (
                    0,
                    0,
                    2,
                )
        finally:
            await engine.dispose()

    asyncio.run(scenario())


type Sessions = async_sessionmaker[AsyncSession]


class _Queue:
    async def publish_review(self, pointer: ReviewPublishPointer) -> None:
        """The pointer is not under test."""


async def _store(
    sessions: Sessions, run_id: UUID, *found: tuple[int, str, str]
) -> tuple[list[dict[str, object]], list[Finding]]:
    """The worker's own step for ``(line, severity, title)``: inline part of the POST and rows."""
    async with sessions.begin() as session:
        await session.execute(
            text("UPDATE runs SET worker_id = 'worker' WHERE id = :id"), {"id": run_id}
        )
    answer: dict[str, object] = {
        "findings": [
            {
                "path": "app/f.py",
                "line": line,
                "start_line": None,
                "severity": severity,
                "confidence": 0.95,
                "category": "security",
                "title": title,
                "body": "Do not use eval.",
                "suggestion": None,
                "rule_name": None,
            }
            for line, severity, title in found
        ],
        "summary": {"problem": "Issue found.", "done_well": "Small diff.", "effort": "small"},
    }
    assert await StoreReviewOutput(
        lambda: SqlAlchemyReviewOutputUnitOfWork(sessions),
        _Queue(),
        worker_id="worker",
        expected_attempt=1,
        run_url=lambda _: None,
        parser=NullSuggestionParser(),
    ).execute(run_id, answer)
    async with sessions() as session:
        saved = await session.get(FinalReviewResult, run_id)
        rows = (
            await session.scalars(
                select(Finding).where(Finding.run_id == run_id).order_by(Finding.line_start)
            )
        ).all()
    assert saved is not None
    # A suppressed finding still counts: in the saved result and in the verdict of the body.
    assert sum(saved.result["severity_counts"].values()) == len(found)
    assert len(saved.result["findings"]) == len(found)
    assert "**Verdict:** blocking" in saved.publication_plan["review_body"]
    return saved.publication_plan["findings"], list(rows)


def _run(env: Env, scenario: Callable[[Sessions], Awaitable[None]]) -> None:
    async def main() -> None:
        engine = env.engine()
        try:
            await scenario(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()

    asyncio.run(main())


async def _first_run(sessions: Sessions, comment_ids: tuple[int, ...] = (5001,)) -> UUID:
    run_id = await _seed_run(sessions, head_sha="1" * 40, patch=_PATCH_RUN1)
    await _finalize_and_publish(
        sessions, run_id=run_id, inline_line=2, review_id=101, comment_ids=comment_ids, now=NOW
    )
    return run_id


_EVAL = (4, "high", "Unsafe eval")
_NOTE = (1, "low", "Comment says nothing")


def test_second_run_posts_only_the_new_finding(portal_env: Env) -> None:
    async def scenario(sessions: Sessions) -> None:
        await _first_run(sessions)
        second = await _seed_run(sessions, head_sha="2" * 40, patch=_PATCH_RUN2, additions=3)
        posted, (note, eval_) = await _store(sessions, second, _EVAL, _NOTE)
        async with sessions() as session:
            comment_id = await session.scalar(
                select(Comment.id).where(Comment.github_comment_id == 5001)
            )
        assert [item["finding_id"] for item in posted] == [str(note.id)]
        assert eval_.publication_action == "suppressed_duplicate"
        assert eval_.linked_comment_id == comment_id

    _run(portal_env, scenario)


def test_comments_of_another_pull_request_suppress_nothing(portal_env: Env) -> None:
    async def scenario(sessions: Sessions) -> None:
        first = await _first_run(sessions)
        async with sessions.begin() as session:
            await session.execute(
                text("UPDATE runs SET code_change_id = :pr WHERE id = :id"),
                {"pr": PR_NEW, "id": first},
            )
        second = await _seed_run(sessions, head_sha="2" * 40, patch=_PATCH_RUN2, additions=3)
        posted, _ = await _store(sessions, second, _EVAL, _NOTE)
        assert len(posted) == 2

    _run(portal_env, scenario)


def test_two_equal_defects_keep_their_own_threads(portal_env: Env) -> None:
    """Equal code and title differ only by ``occurrence_index``."""
    patch = "@@ -1,1 +1,3 @@\n def f():\n+    return eval(x)\n+    return eval(x)\n"
    found = ((2, "high", "Unsafe eval"), (3, "high", "Unsafe eval"))

    async def scenario(sessions: Sessions) -> None:
        first = await _seed_run(sessions, head_sha="1" * 40, patch=patch, additions=2)
        posted, rows = await _store(sessions, first, *found)
        assert [item["finding_id"] for item in posted] == [str(row.id) for row in rows]
        async with sessions.begin() as session:
            await SqlAlchemyRunLifecycleStore(session).complete_publication(
                first, review_id=101, comment_ids=(5001, 5002), findings_hash="0" * 64, now=NOW
            )
        second = await _seed_run(sessions, head_sha="2" * 40, patch=patch, additions=2)
        posted, rows = await _store(sessions, second, *found)
        async with sessions() as session:
            threads = [
                await session.scalar(
                    select(Comment.github_comment_id).where(Comment.id == row.linked_comment_id)
                )
                for row in rows
            ]
        assert (posted, threads) == ([], [5001, 5002])

    _run(portal_env, scenario)


def test_finding_moved_to_the_body_is_not_repeated(portal_env: Env) -> None:
    async def scenario(sessions: Sessions) -> None:
        patch = _PATCH_RUN1
        first = await _seed_run(sessions, head_sha="1" * 40, patch=patch)
        _, (moved,) = await _store(sessions, first, (2, "high", "Unsafe eval"))
        async with sessions.begin() as session:
            await SqlAlchemyRunLifecycleStore(session).complete_publication(
                first,
                review_id=101,
                comment_ids=(),
                findings_hash="0" * 64,
                moved_to_body_finding_ids=(moved.id,),
                now=NOW,
            )
        second = await _seed_run(sessions, head_sha="2" * 40, patch=_PATCH_RUN2, additions=3)
        posted, (_, eval_) = await _store(sessions, second, _EVAL, _NOTE)
        assert len(posted) == 1
        assert eval_.publication_action == "suppressed_duplicate"
        assert eval_.linked_comment_id is None

    _run(portal_env, scenario)
