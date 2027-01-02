"""Fixed review pricing and per-call share formulas (ADR 0002 §3.1–§3.3, §4.1–§4.2)."""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal
from enum import StrEnum

MONEY_QUANT = Decimal("0.000001")
ZERO = Decimal("0.000000")
CALL_SHARE_FRACTION = Decimal("0.25")
SUMMARY_ONLY_LINE_THRESHOLD = 3000
MULTIPLIER_STEP_LINES = 1000


class PlanTier(StrEnum):
    PAYG = "payg"
    STARTER = "starter"
    PRO = "pro"


UNIT_PRICES: dict[PlanTier, Decimal] = {
    PlanTier.PAYG: Decimal("0.200000"),
    PlanTier.STARTER: Decimal("0.135714"),
    PlanTier.PRO: Decimal("0.116666"),
}

ENGINE_UNITS: dict[str, int] = {
    "fast": 1,
    "deep": 5,
}


def quantize_money(value: Decimal) -> Decimal:
    """Truncate USD amounts to 6 decimal places (ADR 0002 §3.1, §3.2)."""
    return value.quantize(MONEY_QUANT, rounding=ROUND_DOWN)


def unit_price(tier: PlanTier) -> Decimal:
    return UNIT_PRICES[tier]


def engine_price(tier: PlanTier, engine: str) -> Decimal:
    """Price of one review on ``tier`` and ``engine`` at multiplier 1."""
    units = ENGINE_UNITS.get(engine)
    if units is None:
        raise ValueError(f"Unsupported review engine: {engine!r}")
    return quantize_money(UNIT_PRICES[tier] * units)


def pr_multiplier(allowed_changed_lines: int) -> int:
    """Surcharge multiplier from the summary-only allowed-line counter (ADR 0002 §4.2).

    1–1000 lines -> 1; each started extra 1000 lines adds +1; capped at 3 because
    > 3000 lines is summary-only with no LLM call (``P = 0``).
    """
    if allowed_changed_lines <= MULTIPLIER_STEP_LINES:
        return 1
    extra_lines = min(allowed_changed_lines, SUMMARY_ONLY_LINE_THRESHOLD) - MULTIPLIER_STEP_LINES
    return 1 + ((extra_lines + MULTIPLIER_STEP_LINES - 1) // MULTIPLIER_STEP_LINES)


def run_price(
    tier: PlanTier,
    engine: str,
    allowed_changed_lines: int,
    *,
    calls_model: bool,
) -> Decimal:
    """Fixed price ``P`` for a run after diff classification (ADR 0002 §3.2–§3.3, §4.2)."""
    if not calls_model or allowed_changed_lines > SUMMARY_ONLY_LINE_THRESHOLD:
        return ZERO
    return quantize_money(engine_price(tier, engine) * pr_multiplier(allowed_changed_lines))


def call_debit_amount(price_usd: Decimal, already_charged: Decimal) -> Decimal:
    """Per-LLM-call share: 25% of ``P`` rounded down to 6 decimals, capped at remainder.

    Any rounding remainder stays for ``run_settlement`` on ``succeeded`` (ADR 0002 §3.3).
    """
    if price_usd <= ZERO or already_charged >= price_usd:
        return ZERO
    share = quantize_money(price_usd * CALL_SHARE_FRACTION)
    remaining = quantize_money(price_usd - already_charged)
    return min(share, remaining) if share > ZERO else ZERO
