"""Billing configuration flags and FastAPI dependency providers (#371 Part 1)."""

from __future__ import annotations

import os
from collections.abc import Mapping

from fastapi import HTTPException, Request

from app.bootstrap.reviews_api import ReviewsApiResources
from app.modules.billing.application.service import BillingLedgerReadPort
from app.modules.billing.infrastructure.ledger_store import SqlAlchemyBillingLedgerStore

_TRUTHY = frozenset({"1", "true", "yes", "on"})


def billing_enforcement_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Feature flag ``BILLING_ENFORCEMENT`` (defaults to False per ADR 0002 §16)."""
    source = os.environ if environ is None else environ
    raw = source.get("BILLING_ENFORCEMENT", "")
    return raw.strip().lower() in _TRUTHY


def get_billing_ledger_reader(request: Request) -> BillingLedgerReadPort:
    resources = getattr(request.app.state, "reviews_api_resources", None)
    if not isinstance(resources, ReviewsApiResources):
        raise HTTPException(status_code=503, detail="Database is not configured")
    return SqlAlchemyBillingLedgerStore(resources.session_factory)
