"""Valves of the beds."""

OPEN: set[str] = set()


def open_valve(bed: str) -> None:
    OPEN.add(bed)
