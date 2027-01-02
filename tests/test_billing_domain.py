"""Unit tests for billing pricing, grant ordering, availability, debt, and read API (#371)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID

from fastapi.testclient import TestClient

from app.bootstrap.billing import billing_enforcement_enabled, get_billing_ledger_reader
from app.bootstrap.portal_auth import get_auth_scope
from app.common.infrastructure.db.enums import LedgerKind
from app.main import app
from app.modules.auth.application.scope import AuthScope
from app.modules.billing.application.service import (
    BalanceView,
    LedgerEntryView,
    WorkspaceChargeDay,
    WorkspaceChargeSummary,
)
from app.modules.billing.domain.ledger import (
    GrantSnapshot,
    allocate_amount,
    allocate_debt_payoff,
    available_balance_for_engine,
    expired_grant_debt_adjustment,
    grant_sort_key,
)
from app.modules.billing.domain.pricing import (
    PlanTier,
    call_debit_amount,
    engine_price,
    pr_multiplier,
    run_price,
    unit_price,
)

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=UTC)
WS = UUID("10000000-0000-0000-0000-000000000001")
OTHER_WS = UUID("10000000-0000-0000-0000-000000000002")
G1 = UUID("20000000-0000-0000-0000-000000000001")
G2 = UUID("20000000-0000-0000-0000-000000000002")
G3 = UUID("20000000-0000-0000-0000-000000000003")


def _grant(
    grant_id: UUID,
    kind: LedgerKind,
    amount: str,
    *,
    balance: str | None = None,
    expires_in_days: int | None = 30,
    created_offset_s: int = 0,
    held_others: str = "0",
    held_self: str = "0",
    frozen: bool = False,
) -> GrantSnapshot:
    amt = Decimal(amount)
    return GrantSnapshot(
        grant_id=grant_id,
        kind=kind,
        amount_usd=amt,
        balance_usd=amt if balance is None else Decimal(balance),
        expires_at=None if expires_in_days is None else NOW + timedelta(days=expires_in_days),
        created_at=NOW + timedelta(seconds=created_offset_s),
        held_by_others_usd=Decimal(held_others),
        held_by_self_usd=Decimal(held_self),
        withdrawal_frozen=frozen,
    )


def test_pricing_units_multiplier_and_run_price() -> None:
    assert unit_price(PlanTier.PAYG) == Decimal("0.200000")
    assert unit_price(PlanTier.STARTER) == Decimal("0.135714")
    assert unit_price(PlanTier.PRO) == Decimal("0.116666")
    assert engine_price(PlanTier.PAYG, "deep") == Decimal("1.000000")
    assert engine_price(PlanTier.STARTER, "deep") == Decimal("0.678570")
    assert [pr_multiplier(n) for n in (0, 1, 1000, 1001, 2000, 2001, 2500, 3000)] == [
        1,
        1,
        1,
        2,
        2,
        3,
        3,
        3,
    ]
    assert run_price(PlanTier.PAYG, "fast", 1500, calls_model=True) == Decimal("0.400000")
    assert run_price(PlanTier.PAYG, "deep", 2500, calls_model=True) == Decimal("3.000000")
    assert run_price(PlanTier.PAYG, "deep", 3001, calls_model=True) == Decimal("0.000000")
    assert run_price(PlanTier.PAYG, "deep", 100, calls_model=False) == Decimal("0.000000")


def test_call_debit_rounds_down_and_leaves_remainder_for_settlement() -> None:
    price = Decimal("0.135714")
    share = call_debit_amount(price, Decimal("0"))
    assert share == Decimal("0.033928")
    total_after_four = share * 4
    assert total_after_four == Decimal("0.135712")
    assert price - total_after_four == Decimal("0.000002")
    assert call_debit_amount(price, price) == Decimal("0.000000")
    assert call_debit_amount(Decimal("0"), Decimal("0")) == Decimal("0.000000")


def test_grant_ordering_and_deep_hold_isolation() -> None:
    sub = _grant(G1, LedgerKind.SUBSCRIPTION_GRANT, "1.00", expires_in_days=20)
    promo = _grant(G2, LedgerKind.PROMO, "5.00", expires_in_days=10, held_others="3.00")
    top = _grant(G3, LedgerKind.TOP_UP, "2.00", expires_in_days=30, held_others="0.50")

    ordered = sorted([top, promo, sub], key=grant_sort_key)
    assert [g.grant_id for g in ordered] == [G1, G2, G3]

    # Deep excludes promo AND does not subtract holds on promo (ADR §5.2).
    assert available_balance_for_engine([sub, promo, top], "deep", now=NOW) == Decimal("2.500000")
    # Fast includes promo minus its hold.
    assert available_balance_for_engine([sub, promo, top], "fast", now=NOW) == Decimal("4.500000")


def test_equal_expires_at_spends_earlier_created_grant_first() -> None:
    newer = _grant(G2, LedgerKind.TOP_UP, "1.00", expires_in_days=30, created_offset_s=10)
    older = _grant(G1, LedgerKind.TOP_UP, "1.00", expires_in_days=30, created_offset_s=0)
    slices = allocate_amount([newer, older], Decimal("1.50"), "fast", now=NOW)
    assert slices == ((G1, Decimal("1.000000")), (G2, Decimal("0.500000")))


def test_frozen_and_expired_grants_excluded_while_debt_applies_to_all_engines() -> None:
    frozen = _grant(G1, LedgerKind.TOP_UP, "5.00", frozen=True)
    expired_debt = _grant(G2, LedgerKind.TOP_UP, "5.00", balance="-2.00", expires_in_days=-1)
    active = _grant(G3, LedgerKind.TOP_UP, "4.00", expires_in_days=30)

    assert available_balance_for_engine([frozen, expired_debt, active], "fast", now=NOW) == Decimal(
        "2.000000"
    )
    assert available_balance_for_engine([frozen, expired_debt, active], "deep", now=NOW) == Decimal(
        "2.000000"
    )
    assert allocate_amount([frozen, expired_debt, active], Decimal("3.00"), "fast", now=NOW) == (
        (G3, Decimal("3.000000")),
    )


def test_debt_payoff_ignores_promo_and_is_deterministic() -> None:
    d1 = _grant(G1, LedgerKind.TOP_UP, "5.00", balance="-1.00", expires_in_days=-5)
    d2 = _grant(G2, LedgerKind.TOP_UP, "5.00", balance="-2.00", expires_in_days=-1)

    assert allocate_debt_payoff([d2, d1], Decimal("10.00"), incoming_kind=LedgerKind.PROMO) == ()
    assert allocate_debt_payoff([d2, d1], Decimal("2.50"), incoming_kind=LedgerKind.TOP_UP) == (
        (G1, Decimal("1.000000")),
        (G2, Decimal("1.500000")),
    )


def test_expired_grant_refund_and_dispute_keep_negative_only_on_spent_part() -> None:
    applied, offset = expired_grant_debt_adjustment(
        grant_amount=Decimal("10.00"),
        already_refunded_or_disputed=Decimal("0"),
        expired_amount=Decimal("6.00"),
        event_amount=Decimal("10.00"),
    )
    assert (applied, offset) == (Decimal("10.000000"), Decimal("6.000000"))

    # A second event cannot push total refunds + disputes past the grant amount.
    applied2, offset2 = expired_grant_debt_adjustment(
        grant_amount=Decimal("10.00"),
        already_refunded_or_disputed=Decimal("10.00"),
        expired_amount=Decimal("6.00"),
        event_amount=Decimal("2.00"),
    )
    assert (applied2, offset2) == (Decimal("0.000000"), Decimal("0.000000"))


def test_billing_enforcement_defaults_false() -> None:
    assert billing_enforcement_enabled({}) is False
    assert billing_enforcement_enabled({"BILLING_ENFORCEMENT": "true"}) is True
    assert billing_enforcement_enabled({"BILLING_ENFORCEMENT": "0"}) is False


class _FakeReader:
    async def get_balance(self, workspace_id: UUID, *, now: datetime) -> BalanceView:
        return BalanceView(
            workspace_id=workspace_id,
            balance_usd=Decimal("10.000000"),
            debt_usd=Decimal("0.000000"),
            held_usd=Decimal("1.000000"),
            available_fast_usd=Decimal("9.000000"),
            available_deep_usd=Decimal("9.000000"),
        )

    async def list_ledger_entries(
        self, workspace_id: UUID, *, limit: int = 50, offset: int = 0
    ) -> tuple[LedgerEntryView, ...]:
        return (
            LedgerEntryView(
                id=G1,
                workspace_id=workspace_id,
                kind=LedgerKind.TOP_UP,
                amount_usd=Decimal("10.000000"),
                run_id=None,
                grant_id=None,
                usage_event_id=None,
                payment_id=None,
                reason=None,
                expires_at=NOW + timedelta(days=365),
                created_at=NOW,
            ),
        )

    async def get_workspace_charge_summary(
        self, workspace_id: UUID, *, since: datetime, until: datetime
    ) -> WorkspaceChargeSummary:
        return WorkspaceChargeSummary(
            workspace_id=workspace_id,
            since=since,
            until=until,
            total_charged_usd=Decimal("0.400000"),
            days=(WorkspaceChargeDay(day=NOW.date(), charged_usd=Decimal("0.400000")),),
        )


def test_billing_read_endpoints_enforce_workspace_scope_and_serialize_strings() -> None:
    overrides = app.dependency_overrides.copy()
    app.dependency_overrides[get_auth_scope] = lambda: AuthScope(user_id=7, workspace_ids=(WS,))
    app.dependency_overrides[get_billing_ledger_reader] = lambda: _FakeReader()
    try:
        client = TestClient(app)
        bal = client.get(f"/api/workspaces/{WS}/balance")
        assert bal.status_code == 200
        assert bal.json()["availableFastUsd"] == "9.000000"
        assert bal.json()["billingEnforcement"] is False

        assert client.get(f"/api/workspaces/{OTHER_WS}/balance").status_code == 404

        led = client.get(f"/api/workspaces/{WS}/ledger")
        assert led.status_code == 200
        assert led.json()["items"][0]["kind"] == "top_up"

        bad = client.get(
            f"/api/workspaces/{WS}/billing/summary",
            params={"since": "2027-01-02T00:00:00Z", "until": "2027-01-01T00:00:00Z"},
        )
        assert bad.status_code == 422

        summary = client.get(f"/api/workspaces/{WS}/billing/summary")
        assert summary.status_code == 200
        assert summary.json()["totalChargedUsd"] == "0.400000"
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(overrides)
