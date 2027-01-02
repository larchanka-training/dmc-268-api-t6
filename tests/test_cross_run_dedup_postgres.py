"""PostgreSQL integration test for cross-run dedup across two and three runs (#321 Part 1)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.modules.reviews.application.findings_post_processor import FindingsPostProcessor
from app.modules.reviews.application.review_output import ReviewFinding, ReviewOutput, ReviewSummary
from app.modules.reviews.application.store_review_output import hashed_findings
from app.modules.reviews.application.verdict import findings_hash
from app.modules.reviews.infrastructure.models import Comment, Finding
from app.modules.reviews.infrastructure.run_lifecycle_store import SqlAlchemyRunLifecycleStore
from app.modules.reviews.infrastructure.run_repository import SqlAlchemyReviewOutputRepository
from tests.portal_postgres import PR_OPEN, RUN_ATTEMPTED, Env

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
