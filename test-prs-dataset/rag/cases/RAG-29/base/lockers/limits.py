"""What a locker takes."""

MAX_PARCEL_GRAMS = 20_000


def fits_locker(weight_grams: int) -> bool:
    """Tell whether a locker takes the parcel: up to MAX_PARCEL_GRAMS, that weight included."""
    return weight_grams <= MAX_PARCEL_GRAMS
