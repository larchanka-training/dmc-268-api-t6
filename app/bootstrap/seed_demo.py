"""Seed idempotent local quickstart demo data into PostgreSQL.

Intended only for local development (root ``docker-compose.yml`` ``bootstrap`` service).
Requires explicit ``DEMO_SEED_ENABLED=1`` opt-in and refuses deployed environments
(``staging``/``prod``) via ``validate_demo_environment``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import UUID, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.common.infrastructure.db.enums import (
    CodeChangeState,
    Engine,
    FindingCategory,
    FindingSeverity,
    FindingSide,
    ReviewEvent,
    RunState,
    SeverityThreshold,
    WaitForCi,
)
from app.modules.analytics.infrastructure.models import UsageEvent
from app.modules.repositories.application.onboard_repository import load_default_rule_sets
from app.modules.repositories.infrastructure.models import (
    ProviderInstallation,
    Repository,
    RuleVersion,
)
from app.modules.reviews.infrastructure.models import (
    CodeChange,
    CodeChangeDiff,
    Finding,
    PromptVersion,
    Run,
    RunAction,
)
from app.modules.workspaces.domain.status import WorkspaceStatus
from app.modules.workspaces.infrastructure.models import (
    GitHubUserRepositoryAccess,
    GitHubUserWorkspaceAccess,
    Workspace,
)

ALLOWED_DEMO_ENVIRONMENTS = frozenset({"", "local", "dev", "development"})
DEMO_SEED_TRUE_VALUES = frozenset({"1", "true"})
DEMO_NAMESPACE = UUID("6f3e4a92-8b7c-4d21-9c5f-1a2b3c4d5e6f")
DEMO_INSTALLATION_EXTERNAL_ID = 900001
DEMO_PAYMENTS_REPO_EXTERNAL_ID = 900101
DEMO_CHECKOUT_REPO_EXTERNAL_ID = 900102
DEMO_CODE_CHANGE_EXTERNAL_IDS = (901001, 901002, 901003)

_REFUND_PATCH = """\
@@ -14,5 +14,12 @@ def issue_refund(payment_id: str, amount_cents: int) -> Refund:
     payment = load_payment(payment_id)
-    return gateway.refund(payment.charge_id, amount_cents)
+    if payment.owner_id != requester_id:
+        raise PermissionError("forbidden")
+    # TODO: check idempotency key in Redis
+    refund = gateway.refund(payment.charge_id, amount_cents)
+    if refund.amount > payment.amount_cents:
+        raise ValueError("refund exceeds charge")
+    audit_log.record("refund.issued", payment_id=payment_id, amount=amount_cents)
+    return refund
"""

_RETRY_PATCH = """\
@@ -8,4 +8,9 @@ async def dispatch_with_backoff(client: HttpClient, url: str) -> int:
-    response = await client.post(url, content=payload)
+    for attempt in range(3):
+        response = await client.post(url, content=payload)
+        if response.status_code < 500:
+            return response.status_code
+        await asyncio.sleep(0.25 * (attempt + 1))
     return response.status_code
"""


@dataclass(frozen=True)
class DemoSeedResult:
    """Count of newly inserted rows across each seeded table."""

    workspaces: int
    installations: int
    repositories: int
    rule_versions: int
    code_changes: int
    runs: int
    diffs: int
    findings: int
    actions: int
    usage_events: int
    workspace_grants: int = 0
    repository_grants: int = 0

    @property
    def total_inserted(self) -> int:
        return (
            self.workspaces
            + self.installations
            + self.repositories
            + self.rule_versions
            + self.code_changes
            + self.runs
            + self.diffs
            + self.findings
            + self.actions
            + self.usage_events
            + self.workspace_grants
            + self.repository_grants
        )


@dataclass(frozen=True)
class _DemoEntityIds:
    workspace_id: UUID
    installation_id: UUID
    payments_repo_id: UUID
    checkout_repo_id: UUID
    payments_rules_id: UUID
    checkout_rules_id: UUID
    cc_refunds_id: UUID
    cc_retries_id: UUID
    cc_stepper_id: UUID
    run_refunds_id: UUID
    run_retries_id: UUID
    run_stepper_id: UUID
    refunds_base: str
    refunds_head: str
    retries_base: str
    retries_head: str
    stepper_base: str
    stepper_head: str


def _demo_ids() -> _DemoEntityIds:
    return _DemoEntityIds(
        workspace_id=_demo_id("workspace:demo-org"),
        installation_id=_demo_id("installation:demo-org"),
        payments_repo_id=_demo_id("repository:demo-org/payments-api"),
        checkout_repo_id=_demo_id("repository:demo-org/checkout-web"),
        payments_rules_id=_demo_id("rule_version:demo-org/payments-api:v1"),
        checkout_rules_id=_demo_id("rule_version:demo-org/checkout-web:v1"),
        cc_refunds_id=_demo_id("code_change:payments-api:101"),
        cc_retries_id=_demo_id("code_change:payments-api:102"),
        cc_stepper_id=_demo_id("code_change:checkout-web:42"),
        run_refunds_id=_demo_id("run:payments-api:101:1"),
        run_retries_id=_demo_id("run:payments-api:102:1"),
        run_stepper_id=_demo_id("run:checkout-web:42:1"),
        refunds_base=_demo_sha("payments-api:101:base"),
        refunds_head=_demo_sha("payments-api:101:head"),
        retries_base=_demo_sha("payments-api:102:base"),
        retries_head=_demo_sha("payments-api:102:head"),
        stepper_base=_demo_sha("checkout-web:42:base"),
        stepper_head=_demo_sha("checkout-web:42:head"),
    )


def validate_demo_environment(env: Mapping[str, str]) -> None:
    """Require explicit DEMO_SEED_ENABLED opt-in and local DEPLOY_ENVIRONMENT."""
    enabled = env.get("DEMO_SEED_ENABLED", "").strip().lower()
    if enabled not in DEMO_SEED_TRUE_VALUES:
        raise RuntimeError("Refusing to seed demo data unless DEMO_SEED_ENABLED=1 (or true)")
    raw = env.get("DEPLOY_ENVIRONMENT", "")
    normalized = raw.strip().lower()
    if normalized not in ALLOWED_DEMO_ENVIRONMENTS:
        raise RuntimeError(f"Refusing to seed demo data when DEPLOY_ENVIRONMENT={raw!r}")


def parse_demo_github_user_id(env: Mapping[str, str]) -> int | None:
    """Parse optional DEMO_SEED_GITHUB_USER_ID used to grant UI visibility to demo rows."""
    raw = env.get("DEMO_SEED_GITHUB_USER_ID", "").strip()
    if not raw:
        return None
    try:
        user_id = int(raw)
    except ValueError as exc:
        raise RuntimeError(
            f"Invalid DEMO_SEED_GITHUB_USER_ID={raw!r}: expected positive int"
        ) from exc
    if user_id <= 0:
        raise RuntimeError(f"Invalid DEMO_SEED_GITHUB_USER_ID={raw!r}: expected positive int")
    return user_id


def _demo_id(name: str) -> UUID:
    return uuid5(DEMO_NAMESPACE, name)


def _demo_sha(label: str) -> str:
    return sha256(f"demo:{label}".encode()).hexdigest()[:40]


def _demo_key(label: str) -> str:
    return sha256(f"demo-run:{label}".encode()).hexdigest()


def _rules_checksum(rules: list[dict[str, object]]) -> str:
    canonical = json.dumps(rules, sort_keys=True, separators=(",", ":"))
    return sha256(canonical.encode("utf-8")).hexdigest()


def _default_rules_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "review" / "rules"


async def _insert_missing(
    session: AsyncSession,
    model: type[Any],
    rows: Sequence[dict[str, object]],
) -> int:
    if not rows:
        return 0
    stmt = pg_insert(model).values(list(rows)).on_conflict_do_nothing().returning(model.id)
    inserted_ids = (await session.scalars(stmt)).all()
    return len(inserted_ids)


async def _seed_workspaces_and_repositories(
    session: AsyncSession,
    ids: _DemoEntityIds,
    *,
    rules_dir: Path,
    now: datetime,
) -> tuple[int, int, int, int, UUID, UUID]:
    rule_sets = load_default_rule_sets(rules_dir)
    backend_rules = rule_sets["backend"].rules
    frontend_rules = rule_sets["frontend"].rules

    workspaces = await _insert_missing(
        session,
        Workspace,
        [
            {
                "id": ids.workspace_id,
                "name": "Demo Workspace",
                "daily_budget_usd": Decimal("10.000000"),
                "status": WorkspaceStatus.ACTIVE,
            }
        ],
    )

    installations = await _insert_missing(
        session,
        ProviderInstallation,
        [
            {
                "id": ids.installation_id,
                "workspace_id": ids.workspace_id,
                "provider": "github",
                "external_id": DEMO_INSTALLATION_EXTERNAL_ID,
                "account_external_id": DEMO_INSTALLATION_EXTERNAL_ID,
                "provider_metadata": {
                    "account_login": "demo-org",
                    "account_type": "Organization",
                    "demo": True,
                },
            }
        ],
    )

    repositories = await _insert_missing(
        session,
        Repository,
        [
            {
                "id": ids.payments_repo_id,
                "provider_installation_id": ids.installation_id,
                "workspace_id": ids.workspace_id,
                "external_id": DEMO_PAYMENTS_REPO_EXTERNAL_ID,
                "full_name": "demo-org/payments-api",
                "default_branch": "main",
                "web_url": "https://github.com/demo-org/payments-api",
                "enabled": True,
                "installation_available": True,
                "private": False,
                "private_observed_at": now,
                "full_name_observed_at": now,
                "default_engine": Engine.FAST,
                "wait_for_ci": WaitForCi.AUTO,
                "review_event": ReviewEvent.COMMENT,
                "max_comments": 10,
                "branch_filter": [],
                "skip_title_keywords": [],
                "severity_threshold": SeverityThreshold.ALL,
            },
            {
                "id": ids.checkout_repo_id,
                "provider_installation_id": ids.installation_id,
                "workspace_id": ids.workspace_id,
                "external_id": DEMO_CHECKOUT_REPO_EXTERNAL_ID,
                "full_name": "demo-org/checkout-web",
                "default_branch": "main",
                "web_url": "https://github.com/demo-org/checkout-web",
                "enabled": True,
                "installation_available": True,
                "private": False,
                "private_observed_at": now,
                "full_name_observed_at": now,
                "default_engine": Engine.FAST,
                "wait_for_ci": WaitForCi.AUTO,
                "review_event": ReviewEvent.COMMENT,
                "max_comments": 10,
                "branch_filter": ["main"],
                "skip_title_keywords": [],
                "severity_threshold": SeverityThreshold.ALL,
            },
        ],
    )

    rule_versions = await _insert_missing(
        session,
        RuleVersion,
        [
            {
                "id": ids.payments_rules_id,
                "repository_id": ids.payments_repo_id,
                "version": 1,
                "rules": backend_rules,
                "checksum": _rules_checksum(backend_rules),
                "is_active": True,
            },
            {
                "id": ids.checkout_rules_id,
                "repository_id": ids.checkout_repo_id,
                "version": 1,
                "rules": frontend_rules,
                "checksum": _rules_checksum(frontend_rules),
                "is_active": True,
            },
        ],
    )

    resolved_payments_rules_id = (
        await session.scalar(
            select(RuleVersion.id).where(
                RuleVersion.repository_id == ids.payments_repo_id,
                RuleVersion.is_active.is_(True),
            )
        )
        or ids.payments_rules_id
    )
    resolved_checkout_rules_id = (
        await session.scalar(
            select(RuleVersion.id).where(
                RuleVersion.repository_id == ids.checkout_repo_id,
                RuleVersion.is_active.is_(True),
            )
        )
        or ids.checkout_rules_id
    )
    return (
        workspaces,
        installations,
        repositories,
        rule_versions,
        resolved_payments_rules_id,
        resolved_checkout_rules_id,
    )


async def _seed_code_changes(
    session: AsyncSession,
    ids: _DemoEntityIds,
    *,
    now: datetime,
) -> int:
    return await _insert_missing(
        session,
        CodeChange,
        [
            {
                "id": ids.cc_refunds_id,
                "repository_id": ids.payments_repo_id,
                "external_id": DEMO_CODE_CHANGE_EXTERNAL_IDS[0],
                "external_number": 101,
                "title": "feat(payments): enforce ownership and cap on refunds",
                "description": "Adds requester authorization check before issuing refunds.",
                "author_login": "alice",
                "source_branch": "feat/refund-guards",
                "target_branch": "main",
                "base_sha": ids.refunds_base,
                "head_sha": ids.refunds_head,
                "state": CodeChangeState.OPEN,
                "ai_review_labeled": True,
                "ai_review_labeled_at": now - timedelta(hours=3),
                "provider_updated_at": now - timedelta(hours=3),
                "web_url": "https://github.com/demo-org/payments-api/pull/101",
            },
            {
                "id": ids.cc_retries_id,
                "repository_id": ids.payments_repo_id,
                "external_id": DEMO_CODE_CHANGE_EXTERNAL_IDS[1],
                "external_number": 102,
                "title": "fix(webhooks): retry transient 5xx delivery responses",
                "description": "Retries webhook delivery up to three times on 5xx responses.",
                "author_login": "bob",
                "source_branch": "fix/webhook-backoff",
                "target_branch": "main",
                "base_sha": ids.retries_base,
                "head_sha": ids.retries_head,
                "state": CodeChangeState.MERGED,
                "ai_review_labeled": True,
                "ai_review_labeled_at": now - timedelta(hours=6),
                "provider_updated_at": now - timedelta(hours=5),
                "web_url": "https://github.com/demo-org/payments-api/pull/102",
            },
            {
                "id": ids.cc_stepper_id,
                "repository_id": ids.checkout_repo_id,
                "external_id": DEMO_CODE_CHANGE_EXTERNAL_IDS[2],
                "external_number": 42,
                "title": "chore(checkout): prototype stepper layout",
                "description": "Targets experimental integration branch.",
                "author_login": "carol",
                "source_branch": "feat/stepper-v2",
                "target_branch": "experimental/stepper",
                "base_sha": ids.stepper_base,
                "head_sha": ids.stepper_head,
                "state": CodeChangeState.OPEN,
                "ai_review_labeled": True,
                "ai_review_labeled_at": now - timedelta(hours=1),
                "provider_updated_at": now - timedelta(hours=1),
                "web_url": "https://github.com/demo-org/checkout-web/pull/42",
            },
        ],
    )


async def _seed_runs(
    session: AsyncSession,
    ids: _DemoEntityIds,
    *,
    prompt_version_id: UUID,
    payments_rules_id: UUID,
    checkout_rules_id: UUID,
    now: datetime,
) -> int:
    return await _insert_missing(
        session,
        Run,
        [
            {
                "id": ids.run_refunds_id,
                "code_change_id": ids.cc_refunds_id,
                "origin_provider_installation_id": ids.installation_id,
                "base_sha": ids.refunds_base,
                "base_ref": "main",
                "head_sha": ids.refunds_head,
                "state": RunState.SUCCEEDED,
                "trigger": "webhook",
                "triggered_by": "alice",
                "idempotency_key": _demo_key("payments-api:101:v1"),
                "engine": Engine.FAST,
                "rule_version_id": payments_rules_id,
                "prompt_version_id": prompt_version_id,
                "severity_threshold": SeverityThreshold.ALL,
                "max_comments": 10,
                "attempt": 1,
                "diff_snapshotted_at": now - timedelta(hours=3),
                "available_at": now - timedelta(hours=3),
                "started_at": now - timedelta(hours=3),
                "finished_at": now - timedelta(hours=3) + timedelta(seconds=18),
                "review_body": (
                    "## AI Review Summary\n\n"
                    "Reviewed `app/payments/refunds.py`: ownership check looks solid, "
                    "but the refund cap check runs after the external gateway call and a "
                    "partial refund path can skip idempotency."
                ),
                "error_code": None,
                "error_message": None,
            },
            {
                "id": ids.run_retries_id,
                "code_change_id": ids.cc_retries_id,
                "origin_provider_installation_id": ids.installation_id,
                "base_sha": ids.retries_base,
                "base_ref": "main",
                "head_sha": ids.retries_head,
                "state": RunState.SUCCEEDED,
                "trigger": "webhook",
                "triggered_by": "bob",
                "idempotency_key": _demo_key("payments-api:102:v1"),
                "engine": Engine.FAST,
                "rule_version_id": payments_rules_id,
                "prompt_version_id": prompt_version_id,
                "severity_threshold": SeverityThreshold.ALL,
                "max_comments": 10,
                "attempt": 1,
                "diff_snapshotted_at": now - timedelta(hours=6),
                "available_at": now - timedelta(hours=6),
                "started_at": now - timedelta(hours=6),
                "finished_at": now - timedelta(hours=6) + timedelta(seconds=12),
                "review_body": (
                    "## AI Review Summary\n\n"
                    "Reviewed `app/webhooks/retry.py`: bounded retry loop is concise; "
                    "consider documenting backoff jitter."
                ),
                "error_code": None,
                "error_message": None,
            },
            {
                "id": ids.run_stepper_id,
                "code_change_id": ids.cc_stepper_id,
                "origin_provider_installation_id": ids.installation_id,
                "base_sha": ids.stepper_base,
                "base_ref": "experimental/stepper",
                "head_sha": ids.stepper_head,
                "state": RunState.SKIPPED,
                "trigger": "webhook",
                "triggered_by": "carol",
                "idempotency_key": _demo_key("checkout-web:42:v1"),
                "engine": Engine.FAST,
                "rule_version_id": checkout_rules_id,
                "prompt_version_id": prompt_version_id,
                "severity_threshold": None,
                "max_comments": None,
                "attempt": 0,
                "diff_snapshotted_at": None,
                "available_at": now - timedelta(hours=1),
                "started_at": now - timedelta(hours=1),
                "finished_at": now - timedelta(hours=1) + timedelta(seconds=1),
                "review_body": None,
                "error_code": "rule_not_matched",
                "error_message": "Target branch does not match repository branch filter",
            },
        ],
    )


async def _seed_diffs_and_findings(
    session: AsyncSession,
    ids: _DemoEntityIds,
) -> tuple[int, int]:
    diffs = await _insert_missing(
        session,
        CodeChangeDiff,
        [
            {
                "id": _demo_id("diff:payments-api:101:refunds.py"),
                "run_id": ids.run_refunds_id,
                "code_change_id": ids.cc_refunds_id,
                "head_sha": ids.refunds_head,
                "filename": "app/payments/refunds.py",
                "patch": _REFUND_PATCH,
                "review_patch": _REFUND_PATCH,
                "blob_sha": _demo_sha("blob:app/payments/refunds.py"),
                "status": "modified",
                "additions": 8,
                "deletions": 1,
                "changes": 9,
                "summary_only": False,
            },
            {
                "id": _demo_id("diff:payments-api:102:retry.py"),
                "run_id": ids.run_retries_id,
                "code_change_id": ids.cc_retries_id,
                "head_sha": ids.retries_head,
                "filename": "app/webhooks/retry.py",
                "patch": _RETRY_PATCH,
                "review_patch": _RETRY_PATCH,
                "blob_sha": _demo_sha("blob:app/webhooks/retry.py"),
                "status": "modified",
                "additions": 5,
                "deletions": 1,
                "changes": 6,
                "summary_only": False,
            },
        ],
    )

    findings = await _insert_missing(
        session,
        Finding,
        [
            {
                "id": _demo_id("finding:payments-api:101:1"),
                "run_id": ids.run_refunds_id,
                "file_path": "app/payments/refunds.py",
                "line_start": 18,
                "line_end": 20,
                "side": FindingSide.RIGHT,
                "severity": FindingSeverity.HIGH,
                "confidence": Decimal("0.94"),
                "category": FindingCategory.SECURITY,
                "suggestion": (
                    "    if amount_cents <= 0 or amount_cents > payment.amount_cents:\n"
                    '        raise ValueError("refund exceeds charge")\n'
                    "    refund = gateway.refund(payment.charge_id, amount_cents)"
                ),
                "title": "Validate refund amount before calling payment gateway",
                "body": (
                    "The check `refund.amount > payment.amount_cents` executes after "
                    "`gateway.refund(...)` has already transferred funds."
                ),
                "rule_name": "Error Handling Standards",
                "published": True,
                "inline_comment": True,
                "drop_reason": None,
            },
            {
                "id": _demo_id("finding:payments-api:101:2"),
                "run_id": ids.run_refunds_id,
                "file_path": "app/payments/refunds.py",
                "line_start": 17,
                "line_end": 17,
                "side": FindingSide.RIGHT,
                "severity": FindingSeverity.MEDIUM,
                "confidence": Decimal("0.88"),
                "category": FindingCategory.CORRECTNESS,
                "suggestion": None,
                "title": "Leftover TODO without issue owner on refund idempotency",
                "body": (
                    "Track the Redis idempotency key check under an issue number "
                    "or implement it before merging."
                ),
                "rule_name": "Meaningful Comments for Complex Logic",
                "published": True,
                "inline_comment": True,
                "drop_reason": None,
            },
            {
                "id": _demo_id("finding:payments-api:102:1"),
                "run_id": ids.run_retries_id,
                "file_path": "app/webhooks/retry.py",
                "line_start": 12,
                "line_end": 12,
                "side": FindingSide.RIGHT,
                "severity": FindingSeverity.LOW,
                "confidence": Decimal("0.82"),
                "category": FindingCategory.READABILITY,
                "suggestion": None,
                "title": "Note fixed linear backoff choice in helper docstring",
                "body": (
                    "Add a brief comment explaining why linear `0.25 * (attempt + 1)` backoff "
                    "without jitter is sufficient here."
                ),
                "rule_name": "Meaningful Comments for Complex Logic",
                "published": True,
                "inline_comment": True,
                "drop_reason": None,
            },
        ],
    )
    return diffs, findings


async def _seed_actions(
    session: AsyncSession,
    ids: _DemoEntityIds,
    *,
    now: datetime,
) -> int:
    # Construct RunAction directly with literal tool names to satisfy AST contract checks.
    refunds_0 = _demo_id("action:refunds:0")
    refunds_1 = _demo_id("action:refunds:1")
    retries_0 = _demo_id("action:retries:0")
    retries_1 = _demo_id("action:retries:1")
    existing = set(
        (
            await session.scalars(
                select(RunAction.id).where(
                    RunAction.id.in_((refunds_0, refunds_1, retries_0, retries_1))
                )
            )
        ).all()
    )

    to_add = [
        row
        for row in (
            RunAction(
                id=refunds_0,
                run_id=ids.run_refunds_id,
                index=0,
                tool="context.build",
                request={"changed_files": 1},
                response={"status": "ok", "files": ["app/payments/refunds.py"]},
                response_ref=None,
                started_at=now - timedelta(hours=3),
                duration_ms=420,
            ),
            RunAction(
                id=refunds_1,
                run_id=ids.run_refunds_id,
                index=1,
                tool="llm.call",
                request={"operation": "review", "model": "mistral-small-4"},
                response={"status": "ok", "findings": 2},
                response_ref=None,
                started_at=now - timedelta(hours=3) + timedelta(seconds=2),
                duration_ms=4120,
            ),
            RunAction(
                id=retries_0,
                run_id=ids.run_retries_id,
                index=0,
                tool="context.build",
                request={"changed_files": 1},
                response={"status": "ok", "files": ["app/webhooks/retry.py"]},
                response_ref=None,
                started_at=now - timedelta(hours=6),
                duration_ms=310,
            ),
            RunAction(
                id=retries_1,
                run_id=ids.run_retries_id,
                index=1,
                tool="llm.call",
                request={"operation": "review", "model": "mistral-small-4"},
                response={"status": "ok", "findings": 1},
                response_ref=None,
                started_at=now - timedelta(hours=6) + timedelta(seconds=1),
                duration_ms=3150,
            ),
        )
        if row.id not in existing
    ]
    if not to_add:
        return 0
    session.add_all(to_add)
    await session.flush()
    return len(to_add)


async def _seed_usage_events(session: AsyncSession, ids: _DemoEntityIds) -> int:
    return await _insert_missing(
        session,
        UsageEvent,
        [
            {
                "id": _demo_id("usage:refunds:1"),
                "run_id": ids.run_refunds_id,
                "workspace_id": ids.workspace_id,
                "provider": "eurouter",
                "model": "mistral-small-4",
                "operation": "review",
                "tokens_in": 1840,
                "tokens_out": 312,
                "cache_read_tokens": 640,
                "cost_usd": Decimal("0.000420"),
            },
            {
                "id": _demo_id("usage:retries:1"),
                "run_id": ids.run_retries_id,
                "workspace_id": ids.workspace_id,
                "provider": "eurouter",
                "model": "mistral-small-4",
                "operation": "review",
                "tokens_in": 1210,
                "tokens_out": 195,
                "cache_read_tokens": 420,
                "cost_usd": Decimal("0.000275"),
            },
        ],
    )


async def _seed_github_user_grants(
    session: AsyncSession,
    *,
    github_user_id: int | None,
    workspace_id: UUID,
    installation_id: UUID,
    repository_external_ids: Sequence[int],
) -> tuple[int, int]:
    if github_user_id is None:
        return 0, 0
    ws_stmt = (
        pg_insert(GitHubUserWorkspaceAccess)
        .values([{"github_user_id": github_user_id, "workspace_id": workspace_id}])
        .on_conflict_do_nothing()
        .returning(GitHubUserWorkspaceAccess.workspace_id)
    )
    ws_inserted = len((await session.scalars(ws_stmt)).all())

    repo_rows = [
        {
            "github_user_id": github_user_id,
            "provider_installation_id": installation_id,
            "repository_external_id": ext_id,
        }
        for ext_id in repository_external_ids
    ]
    repo_stmt = (
        pg_insert(GitHubUserRepositoryAccess)
        .values(repo_rows)
        .on_conflict_do_nothing()
        .returning(GitHubUserRepositoryAccess.repository_external_id)
    )
    repo_inserted = len((await session.scalars(repo_stmt)).all())
    return ws_inserted, repo_inserted


async def seed_demo_data(
    session: AsyncSession,
    *,
    rules_dir: Path | None = None,
    now: datetime | None = None,
    github_user_id: int | None = None,
) -> DemoSeedResult:
    """Insert deterministic local quickstart demo data without modifying existing rows."""
    resolved_now = now if now is not None else datetime.now(UTC)
    resolved_rules_dir = rules_dir if rules_dir is not None else _default_rules_dir()

    prompt_version_id = await session.scalar(
        select(PromptVersion.id).where(
            PromptVersion.key == "review.system",
            PromptVersion.is_active.is_(True),
        )
    )
    if prompt_version_id is None:
        raise RuntimeError(
            "Active review.system prompt version not found; "
            "run python -m app.bootstrap.seed_prompts first"
        )

    ids = _demo_ids()
    (
        workspaces,
        installations,
        repositories,
        rule_versions,
        payments_rules_id,
        checkout_rules_id,
    ) = await _seed_workspaces_and_repositories(
        session,
        ids,
        rules_dir=resolved_rules_dir,
        now=resolved_now,
    )
    code_changes = await _seed_code_changes(session, ids, now=resolved_now)
    runs = await _seed_runs(
        session,
        ids,
        prompt_version_id=prompt_version_id,
        payments_rules_id=payments_rules_id,
        checkout_rules_id=checkout_rules_id,
        now=resolved_now,
    )
    diffs, findings = await _seed_diffs_and_findings(session, ids)
    actions = await _seed_actions(session, ids, now=resolved_now)
    usage_events = await _seed_usage_events(session, ids)
    workspace_grants, repository_grants = await _seed_github_user_grants(
        session,
        github_user_id=github_user_id,
        workspace_id=ids.workspace_id,
        installation_id=ids.installation_id,
        repository_external_ids=(
            DEMO_PAYMENTS_REPO_EXTERNAL_ID,
            DEMO_CHECKOUT_REPO_EXTERNAL_ID,
        ),
    )

    return DemoSeedResult(
        workspaces=workspaces,
        installations=installations,
        repositories=repositories,
        rule_versions=rule_versions,
        code_changes=code_changes,
        runs=runs,
        diffs=diffs,
        findings=findings,
        actions=actions,
        usage_events=usage_events,
        workspace_grants=workspace_grants,
        repository_grants=repository_grants,
    )


async def _run_seed(
    database_url: str,
    rules_dir: Path,
    *,
    github_user_id: int | None = None,
) -> DemoSeedResult:
    engine = create_async_engine(database_url, pool_pre_ping=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            result = await seed_demo_data(
                session,
                rules_dir=rules_dir,
                github_user_id=github_user_id,
            )
            await session.commit()
            return result
    finally:
        await engine.dispose()


def main() -> None:
    """Run the idempotent local demo seed command."""
    parser = argparse.ArgumentParser(
        description="Seed deterministic quickstart demo data into PostgreSQL."
    )
    parser.add_argument("--rules-dir", type=Path, default=_default_rules_dir())
    args = parser.parse_args()
    validate_demo_environment(os.environ)
    github_user_id = parse_demo_github_user_id(os.environ)
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        parser.error("DATABASE_URL must be set")
    result = asyncio.run(_run_seed(database_url, args.rules_dir, github_user_id=github_user_id))
    print(
        f"Seeded demo data: {result.runs} run(s), {result.findings} finding(s) "
        f"({result.total_inserted} row(s) total)."
    )


if __name__ == "__main__":
    main()
