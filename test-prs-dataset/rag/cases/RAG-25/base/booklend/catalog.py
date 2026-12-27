"""Book titles and shelf labels for printed slips."""

SHELF_LABELS: dict[str, str] = {
    "fiction": "FIC",
    "poetry": "POE",
}


def shelf_label(subject: str) -> str:
    return SHELF_LABELS[subject]


def slip_title(title: str) -> str:
    return title.strip().title()
