"""Open orders by table."""

_ORDERS: dict[int, list[int]] = {4: [1250, 780], 7: [2400]}


def table_total(table: int) -> int:
    return sum(_ORDERS.get(table, []))
