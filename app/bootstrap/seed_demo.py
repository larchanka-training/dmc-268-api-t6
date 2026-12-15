"""Seed idempotent local quickstart demo data into PostgreSQL.

Intended only for local development (root ``docker-compose.yml`` ``bootstrap`` service).
Refuses deployed environments (``staging``/``prod``) via ``validate_demo_environment``.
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
from app.modules.workspaces.infrastructure.models import Workspace

ALLOWED_DEMO_ENVIRONMENTS = frozenset({"", "local", "dev", "development"})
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
        )


def validate_demo_environment(env: Mapping[str, str]) -> None:
    """Refuse demo seeding outside local/development environments."""
    raw = env.get("DEPLOY_ENVIRONMENT", "")
    normalized = raw.strip().lower()
    if normalized not in ALLOWED_DEMO_ENVIRONMENTS:
        raise RuntimeError(f"Refusing to seed demo data when DEPLOY_ENVIRONMENT={raw!r}")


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


async def seed_demo_data(
    session: AsyncSession,
    *,
    rules_dir: Path | None = None,
    now: datetime | None = None,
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

    rule_sets = load_default_rule_sets(resolved_rules_dir)
    backend_rules = rule_sets["backend"].rules
    frontend_rules = rule_sets["frontend"].rules

    workspace_id = _demo_id("workspace:demo-org")
    installation_id = _demo_id("installation:demo-org")
    payments_repo_id = _demo_id("repository:demo-org/payments-api")
    checkout_repo_id = _demo_id("repository:demo-org/checkout-web")
    payments_rules_id = _demo_id("rule_version:demo-org/payments-api:v1")
    checkout_rules_id = _demo_id("rule_version:demo-org/checkout-web:v1")

    workspaces = await _insert_missing(
        session,
        Workspace,
        [
            {
                "id": workspace_id,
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
                "id": installation_id,
                "workspace_id": workspace_id,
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
                "id": payments_repo_id,
                "provider_installation_id": installation_id,
                "workspace_id": workspace_id,
                "external_id": DEMO_PAYMENTS_REPO_EXTERNAL_ID,
                "full_name": "demo-org/payments-api",
                "default_branch": "main",
                "web_url": "https://github.com/demo-org/payments-api",
                "enabled": True,
                "installation_available": True,
                "private": False,
                "private_observed_at": resolved_now,
                "full_name_observed_at": resolved_now,
                "default_engine": Engine.FAST,
                "wait_for_ci": WaitForCi.AUTO,
                "review_event": ReviewEvent.COMMENT,
                "max_comments": 10,
                "branch_filter": [],
                "skip_title_keywords": [],
                "severity_threshold": SeverityThreshold.ALL,
            },
            {
                "id": checkout_repo_id,
                "provider_installation_id": installation_id,
                "workspace_id": workspace_id,
                "external_id": DEMO_CHECKOUT_REPO_EXTERNAL_ID,
                "full_name": "demo-org/checkout-web",
                "default_branch": "main",
                "web_url": "https://github.com/demo-org/checkout-web",
                "enabled": True,
                "installation_available": True,
                "private": False,
                "private_observed_at": resolved_now,
                "full_name_observed_at": resolved_now,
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
                "id": payments_rules_id,
                "repository_id": payments_repo_id,
                "version": 1,
                "rules": backend_rules,
                "checksum": _rules_checksum(backend_rules),
                "is_active": True,
            },
            {
                "id": checkout_rules_id,
                "repository_id": checkout_repo_id,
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
                RuleVersion.repository_id == payments_repo_id,
                RuleVersion.is_active.is_(True),
            )
        )
        or payments_rules_id
    )
    resolved_checkout_rules_id = (
        await session.scalar(
            select(RuleVersion.id).where(
                RuleVersion.repository_id == checkout_repo_id,
                RuleVersion.is_active.is_(True),
            )
        )
        or checkout_rules_id
    )

    cc_refunds_id = _demo_id("code_change:payments-api:101")
    cc_retries_id = _demo_id("code_change:payments-api:102")
    cc_stepper_id = _demo_id("code_change:checkout-web:42")

    refunds_base = _demo_sha("payments-api:101:base")
    refunds_head = _demo_sha("payments-api:101:head")
    retries_base = _demo_sha("payments-api:102:base")
    retries_head = _demo_sha("payments-api:102:head")
    stepper_base = _demo_sha("checkout-web:42:base")
    stepper_head = _demo_sha("checkout-web:42:head")

    code_changes = await _insert_missing(
        session,
        CodeChange,
        [
            {
                "id": cc_refunds_id,
                "repository_id": payments_repo_id,
                "external_id": DEMO_CODE_CHANGE_EXTERNAL_IDS[0],
                "external_number": 101,
                "title": "feat(payments): enforce ownership and cap on refunds",
                "description": "Adds requester authorization check before issuing refunds.",
                "author_login": "alice",
                "source_branch": "feat/refund-guards",
                "target_branch": "main",
                "base_sha": refunds_base,
                "head_sha": refunds_head,
                "state": CodeChangeState.OPEN,
                "ai_review_labeled": True,
                "ai_review_labeled_at": resolved_now - timedelta(hours=3),
                "provider_updated_at": resolved_now - timedelta(hours=3),
                "web_url": "https://github.com/demo-org/payments-api/pull/101",
            },
            {
                "id": cc_retries_id,
                "repository_id": payments_repo_id,
                "external_id": DEMO_CODE_CHANGE_EXTERNAL_IDS[1],
                "external_number": 102,
                "title": "fix(webhooks): retry transient 5xx delivery responses",
                "description": "Retries webhook delivery up to three times on 5xx responses.",
                "author_login": "bob",
                "source_branch": "fix/webhook-backoff",
                "target_branch": "main",
                "base_sha": retries_base,
                "head_sha": retries_head,
                "state": CodeChangeState.MERGED,
                "ai_review_labeled": True,
                "ai_review_labeled_at": resolved_now - timedelta(hours=6),
                "provider_updated_at": resolved_now - timedelta(hours=5),
                "web_url": "https://github.com/demo-org/payments-api/pull/102",
            },
            {
                "id": cc_stepper_id,
                "repository_id": checkout_repo_id,
                "external_id": DEMO_CODE_CHANGE_EXTERNAL_IDS[2],
                "external_number": 42,
                "title": "chore(checkout): prototype stepper layout",
                "description": "Targets experimental integration branch.",
                "author_login": "carol",
                "source_branch": "feat/stepper-v2",
                "target_branch": "experimental/stepper",
                "base_sha": stepper_base,
                "head_sha": stepper_head,
                "state": CodeChangeState.OPEN,
                "ai_review_labeled": True,
                "ai_review_labeled_at": resolved_now - timedelta(hours=1),
                "provider_updated_at": resolved_now - timedelta(hours=1),
                "web_url": "https://github.com/demo-org/checkout-web/pull/42",
            },
        ],
    )

    run_refunds_id = _demo_id("run:payments-api:101:1")
    run_retries_id = _demo_id("run:payments-api:102:1")
    run_stepper_id = _demo_id("run:checkout-web:42:1")

    runs = await _insert_missing(
        session,
        Run,
        [
            {
                "id": run_refunds_id,
                "code_change_id": cc_refunds_id,
                "origin_provider_installation_id": installation_id,
                "base_sha": refunds_base,
                "base_ref": "main",
                "head_sha": refunds_head,
                "state": RunState.SUCCEEDED,
                "trigger": "webhook",
                "triggered_by": "alice",
                "idempotency_key": _demo_key("payments-api:101:v1"),
                "engine": Engine.FAST,
                "rule_version_id": resolved_payments_rules_id,
                "prompt_version_id": prompt_version_id,
                "severity_threshold": SeverityThreshold.ALL,
                "max_comments": 10,
                "attempt": 1,
                "diff_snapshotted_at": resolved_now - timedelta(hours=3),
                "available_at": resolved_now - timedelta(hours=3),
                "started_at": resolved_now - timedelta(hours=3),
                "finished_at": resolved_now - timedelta(hours=3) + timedelta(seconds=18),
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
                "id": run_retries_id,
                "code_change_id": cc_retries_id,
                "origin_provider_installation_id": installation_id,
                "base_sha": retries_base,
                "base_ref": "main",
                "head_sha": retries_head,
                "state": RunState.SUCCEEDED,
                "trigger": "webhook",
                "triggered_by": "bob",
                "idempotency_key": _demo_key("payments-api:102:v1"),
                "engine": Engine.FAST,
                "rule_version_id": resolved_payments_rules_id,
                "prompt_version_id": prompt_version_id,
                "severity_threshold": SeverityThreshold.ALL,
                "max_comments": 10,
                "attempt": 1,
                "diff_snapshotted_at": resolved_now - timedelta(hours=6),
                "available_at": resolved_now - timedelta(hours=6),
                "started_at": resolved_now - timedelta(hours=6),
                "finished_at": resolved_now - timedelta(hours=6) + timedelta(seconds=12),
                "review_body": (
                    "## AI Review Summary\n\n"
                    "Reviewed `app/webhooks/retry.py`: bounded retry loop is concise; "
                    "consider documenting backoff jitter."
                ),
                "error_code": None,
                "error_message": None,
            },
            {
                "id": run_stepper_id,
                "code_change_id": cc_stepper_id,
                "origin_provider_installation_id": installation_id,
                "base_sha": stepper_base,
                "base_ref": "experimental/stepper",
                "head_sha": stepper_head,
                "state": RunState.SKIPPED,
                "trigger": "webhook",
                "triggered_by": "carol",
                "idempotency_key": _demo_key("checkout-web:42:v1"),
                "engine": Engine.FAST,
                "rule_version_id": resolved_checkout_rules_id,
                "prompt_version_id": prompt_version_id,
                "severity_threshold": None,
                "max_comments": None,
                "attempt": 0,
                "diff_snapshotted_at": None,
                "available_at": resolved_now - timedelta(hours=1),
                "started_at": resolved_now - timedelta(hours=1),
                "finished_at": resolved_now - timedelta(hours=1) + timedelta(seconds=1),
                "review_body": None,
                "error_code": "rule_not_matched",
                "error_message": "Target branch does not match repository branch filter",
            },
        ],
    )

    diffs = await _insert_missing(
        session,
        CodeChangeDiff,
        [
            {
                "id": _demo_id("diff:payments-api:101:refunds.py"),
                "run_id": run_refunds_id,
                "code_change_id": cc_refunds_id,
                "head_sha": refunds_head,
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
                "run_id": run_retries_id,
                "code_change_id": cc_retries_id,
                "head_sha": retries_head,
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
                "run_id": run_refunds_id,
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
                "run_id": run_refunds_id,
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
                "run_id": run_retries_id,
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

    actions = await _insert_missing(
        session,
        RunAction,
        [
            {
                "id": _demo_id("action:refunds:0"),
                "run_id": run_refunds_id,
                "index": 0,
                "tool": "context.build",
                "request": {"changed_files": 1},
                "response": {"status": "ok", "files": ["app/payments/refunds.py"]},
                "response_ref": None,
                "started_at": resolved_now - timedelta(hours=3),
                "duration_ms": 420,
            },
            {
                "id": _demo_id("action:refunds:1"),
                "run_id": run_refunds_id,
                "index": 1,
                "tool": "llm.call",
                "request": {"operation": "review", "model": "mistral-small-4"},
                "response": {"status": "ok", "findings": 2},
                "response_ref": None,
                "started_at": resolved_now - timedelta(hours=3) + timedelta(seconds=2),
                "duration_ms": 4120,
            },
            {
                "id": _demo_id("action:retries:0"),
                "run_id": run_retries_id,
                "index": 0,
                "tool": "context.build",
                "request": {"changed_files": 1},
                "response": {"status": "ok", "files": ["app/webhooks/retry.py"]},
                "response_ref": None,
                "started_at": resolved_now - timedelta(hours=6),
                "duration_ms": 310,
            },
            {
                "id": _demo_id("action:retries:1"),
                "run_id": run_retries_id,
                "index": 1,
                "tool": "llm.call",
                "request": {"operation": "review", "model": "mistral-small-4"},
                "response": {"status": "ok", "findings": 1},
                "response_ref": None,
                "started_at": resolved_now - timedelta(hours=6) + timedelta(seconds=1),
                "duration_ms": 3150,
            },
            {
                "id": _demo_id("action:stepper:0"),
                "run_id": run_stepper_id,
                "index": 0,
                "tool": "run.guard",
                "request": {"target_branch": "experimental/stepper", "branch_filter": ["main"]},
                "response": {"decision": "skip", "reason": "rule_not_matched"},
                "response_ref": None,
                "started_at": resolved_now - timedelta(hours=1),
                "duration_ms": 12,
            },
        ],
    )

    usage_events = await _insert_missing(
        session,
        UsageEvent,
        [
            {
                "id": _demo_id("usage:refunds:1"),
                "run_id": run_refunds_id,
                "workspace_id": workspace_id,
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
                "run_id": run_retries_id,
                "workspace_id": workspace_id,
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
    )


async def _run_seed(database_url: str, rules_dir: Path) -> DemoSeedResult:
    engine = create_async_engine(database_url, pool_pre_ping=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as session:
            result = await seed_demo_data(session, rules_dir=rules_dir)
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
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        parser.error("DATABASE_URL must be set")
    result = asyncio.run(_run_seed(database_url, args.rules_dir))
    print(
        f"Seeded demo data: {result.runs} run(s), {result.findings} finding(s) "
        f"({result.total_inserted} row(s) total)."
    )


if __name__ == "__main__":
    main()
