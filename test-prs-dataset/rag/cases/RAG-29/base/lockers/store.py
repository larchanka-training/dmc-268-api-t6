"""Parcels waiting in lockers."""

STORED: list[str] = []


def put_parcel(parcel_id: str) -> None:
    STORED.append(parcel_id)
