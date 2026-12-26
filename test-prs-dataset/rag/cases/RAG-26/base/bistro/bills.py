"""Bills of the tables."""

from .orders import table_total
from .pricing import add_service_charge


def bill_cents(table: int) -> int:
    return add_service_charge(table_total(table), 25)
