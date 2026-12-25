"""Redis persistence for the last verified ECB EUR/USD spot quote (#668).

Misses, malformed entries, expired observations, or unreachable Redis never fail
review processing. Reads and writes share a 0.2 s socket/asyncio timeout and
store ``Decimal`` rates verbatim as strings. Older observations never overwrite
newer valid ones.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from app.modules.reviews.infrastructure.llm.ecb_fx import (
    ECB_SERIES,
    MAX_OBSERVATION_AGE_DAYS,
    FxQuote,
)

_LOGGER = logging.getLogger(__name__)

ECB_FX_REDIS_KEY = f"fx:ecb:{ECB_SERIES}:v1"
ECB_FX_REDIS_TIMEOUT_SECONDS = 0.2
_MAX_VALUE_BYTES = 4096
_TTL_SECONDS = (MAX_OBSERVATION_AGE_DAYS + 1) * 86_400
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class _Redis(Protocol):
    async def get(self, name: str) -> bytes | str | None: ...

    async def set(self, name: str, value: str, ex: int | None = None) -> object: ...


def _serialize_quote(quote: FxQuote) -> str:
    payload = {
        "source": quote.source,
        "observation_date": quote.observation_date.isoformat(),
        "rate_usd_per_eur": str(quote.rate_usd_per_eur),
        "retrieved_at": quote.retrieved_at.astimezone(UTC).isoformat(),
    }
    return json.dumps(payload, separators=(",", ":"), sort_keys=True)


def _deserialize_quote(raw: bytes | str) -> FxQuote | None:
    try:
        raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
        if len(raw_bytes) > _MAX_VALUE_BYTES:
            return None
        parsed: Any = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, dict):
            return None
        source = parsed.get("source")
        rate_text = parsed.get("rate_usd_per_eur")
        date_text = parsed.get("observation_date")
        retrieved_text = parsed.get("retrieved_at")
        if (
            not isinstance(source, str)
            or source != ECB_SERIES
            or not isinstance(rate_text, str)
            or not isinstance(date_text, str)
            or not isinstance(retrieved_text, str)
        ):
            return None
        if _DATE_RE.fullmatch(date_text) is None:
            return None
        observation_date = date.fromisoformat(date_text)
        rate = Decimal(rate_text)
        if not rate.is_finite() or rate <= 0:
            return None
        retrieved_at = datetime.fromisoformat(retrieved_text)
        if retrieved_at.tzinfo is None or retrieved_at.utcoffset() is None:
            return None
        return FxQuote(
            rate_usd_per_eur=rate,
            observation_date=observation_date,
            source=source,
            retrieved_at=retrieved_at.astimezone(UTC),
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, InvalidOperation):
        return None


class RedisFxQuoteStore:
    """Fail-open Redis store for the latest verified ECB FX quote."""

    def __init__(
        self,
        redis: _Redis,
        *,
        key: str = ECB_FX_REDIS_KEY,
        timeout_seconds: float = ECB_FX_REDIS_TIMEOUT_SECONDS,
        wall_clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._redis = redis
        self._key = key
        self._timeout_seconds = timeout_seconds
        self._wall_clock = wall_clock or (lambda: datetime.now(UTC))

    async def load(self) -> FxQuote | None:
        try:
            async with asyncio.timeout(self._timeout_seconds):
                raw = await self._redis.get(self._key)
        except Exception as exc:
            _LOGGER.warning("ECB quote Redis load failed; error_type=%s", type(exc).__name__)
            return None
        if raw is None:
            return None
        quote = _deserialize_quote(raw)
        if quote is None:
            _LOGGER.warning("ECB quote Redis entry is invalid; key=%s", self._key)
            return None
        return quote

    async def save(self, quote: FxQuote) -> None:
        try:
            async with asyncio.timeout(self._timeout_seconds):
                raw = await self._redis.get(self._key)
                if raw is not None:
                    existing = _deserialize_quote(raw)
                    today_utc = self._wall_clock().astimezone(UTC).date()
                    if (
                        existing is not None
                        and existing.observation_date <= today_utc
                        and existing.observation_date > quote.observation_date
                    ):
                        return
                encoded = _serialize_quote(quote)
                await self._redis.set(self._key, encoded, ex=_TTL_SECONDS)
        except Exception as exc:
            _LOGGER.warning("ECB quote Redis save failed; error_type=%s", type(exc).__name__)
