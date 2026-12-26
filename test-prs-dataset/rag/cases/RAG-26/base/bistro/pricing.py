"""Price arithmetic."""


def add_service_charge(amount_cents: int, percent: int) -> int:
    """Return the amount with a service charge of `percent` percent on top.

    `percent` is a whole number from 0 to 100.
    """
    return amount_cents * (100 + percent) // 100
