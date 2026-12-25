"""SQL form of ``is_summary_only_stop`` for a ``context_payloads.summary`` document."""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, literal_column

# Used by ContextPayload's partial index; mirrored (not imported) by migration 20261214_0073 (#627).
SUMMARY_ONLY_STOP_INDEX_WHERE = (
    "(summary ->> 'status') = 'summary_only' AND (summary -> 'summary_only_stop') = 'true'::jsonb"
)


def summary_only_stop_conditions(summary: Any) -> tuple[ColumnElement[bool], ColumnElement[bool]]:
    """Match the stage stop: ``status == summary_only`` and ``summary_only_stop == true``.

    The same rule as ``app.modules.reviews.application.check_runs.is_summary_only_stop``.
    The JSONB boolean equality matches ``ix_context_payloads_summary_only_stop`` and
    rejects builder payloads (which carry ``status == summary_only`` without the stop
    marker) as well as non-boolean values such as ``"true"``.
    """
    return (
        summary["status"].astext == "summary_only",
        summary.op("->")("summary_only_stop") == literal_column("'true'::jsonb"),
    )
