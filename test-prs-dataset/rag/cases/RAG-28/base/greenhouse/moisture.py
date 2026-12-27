"""Soil moisture of the beds."""

DRY_PERCENT = 30


def needs_water(moisture_percent: int) -> bool:
    """Tell whether a bed is dry: true when its moisture is below DRY_PERCENT."""
    return moisture_percent < DRY_PERCENT
