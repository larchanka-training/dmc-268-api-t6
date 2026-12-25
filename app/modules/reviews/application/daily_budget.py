"""The Workspace daily budget rule of PIPELINE_SPEC §5.3, one for worker and summary (#401)."""

from __future__ import annotations

from decimal import Decimal

# §5.3: a Run does not start when the day's remainder is below the fast run limit.
FAST_RUN_COST_LIMIT = Decimal("0.50")


def daily_budget_paused(daily_budget_usd: Decimal, spent_today_usd: Decimal) -> bool:
    """Whether the remaining UTC day budget is strictly below ``FAST_RUN_COST_LIMIT``.

    ``daily_budget_usd = 0`` means that no daily limit is configured.
    """
    return daily_budget_usd > 0 and daily_budget_usd - spent_today_usd < FAST_RUN_COST_LIMIT
