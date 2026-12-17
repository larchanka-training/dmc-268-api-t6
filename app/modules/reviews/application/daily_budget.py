"""The Workspace daily budget rule of PIPELINE_SPEC §5.3, one for runs and simulations (#311)."""

from __future__ import annotations

from decimal import Decimal

FAST_RUN_COST_LIMIT = Decimal("0.50")


def daily_budget_paused(daily_budget_usd: Decimal, spent_today_usd: Decimal) -> bool:
    """Whether the rest of the UTC day's budget is below the fast run limit.

    ``daily_budget_usd = 0`` means that no daily limit is configured.
    """
    return daily_budget_usd > 0 and daily_budget_usd - spent_today_usd < FAST_RUN_COST_LIMIT
