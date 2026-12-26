"""One eval recording prices every call from one ECB quote cache."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest

import review.scripts.eval_live as eval_live_module
from app.modules.reviews.infrastructure.llm.ecb_fx import (
    COLD_FAILURE_BACKOFF_SECONDS,
    REFRESH_INTERVAL_SECONDS,
)
from app.modules.reviews.infrastructure.llm.settings import LlmSettings
from review.scripts.eval_live import RecorderError, record_live
from tests.eval_live_fakes import (
    BACKEND_RULES,
    FRONTEND_RULES,
    RECORDED_AT,
    SYSTEM,
    VALID,
    FakeTransport,
    answer,
    fixture_root,
    settings,
)

CASES = ("SEC-01", "SEC-02")
EUROUTER_URL = "https://api.eurouter.ai/api/v1"


@pytest.fixture(autouse=True)
def no_real_network(monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a test must not reach the network")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)


class FakeEcb:
    """An ECB endpoint and the monotonic clock that the recorder's cache and sleeps share."""

    def __init__(self, *, answers: range) -> None:
        self.answers = answers  # request numbers, from 1, that get a quote; others time out
        self.requests: list[httpx.Request] = []
        self.sleeps: list[float] = []
        self.now = 1_000.0
        self.transport = httpx.MockTransport(self._respond)

    def _respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if len(self.requests) not in self.answers:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(
            200,
            text=(
                "KEY,FREQ,CURRENCY,CURRENCY_DENOM,EXR_TYPE,EXR_SUFFIX,TIME_PERIOD,OBS_VALUE\n"
                f"EXR.D.USD.EUR.SP00.A,D,USD,EUR,SP00,A,{datetime.now(UTC).date()},1.20\n"
            ),
        )

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def eurouter_settings(*, primary: bool = True, fallback: bool = True) -> LlmSettings:
    base = settings()
    assert base.fallback is not None
    return replace(
        base,
        primary=replace(base.primary, base_url=EUROUTER_URL) if primary else base.primary,
        fallback=replace(base.fallback, base_url=EUROUTER_URL) if fallback else base.fallback,
    )


def record(
    root: Path, ecb: FakeEcb, transport: FakeTransport, model_settings: LlmSettings
) -> dict[str, Any]:
    shared_fx = partial(
        eval_live_module._shared_fx, transport=ecb.transport, clock=ecb.clock, sleep=ecb.sleep
    )
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(eval_live_module, "_shared_fx", shared_fx)
        return asyncio.run(
            record_live(
                root,
                model_settings,
                system_prompt=SYSTEM,
                backend_rules=BACKEND_RULES,
                frontend_rules=FRONTEND_RULES,
                transport=transport,
                recorded_at=RECORDED_AT,
            )
        )


def valid_answers() -> FakeTransport:
    return FakeTransport([answer("primary-model", VALID) for _ in CASES])


def accepted(manifest: dict[str, Any]) -> list[str]:
    cases = manifest["run_metadata"]["cases"]
    return [case_id for case_id in cases if cases[case_id]["gateway_status"] == "accepted"]


def test_one_recording_asks_ecb_once_for_all_cases(tmp_path: Path) -> None:
    ecb = FakeEcb(answers=range(1, 100))

    manifest = record(fixture_root(tmp_path, CASES), ecb, valid_answers(), eurouter_settings())

    assert len(ecb.requests) == 1
    assert ecb.sleeps == []
    assert accepted(manifest) == list(CASES)


def test_a_late_quote_still_gives_a_publishable_recording(tmp_path: Path) -> None:
    ecb = FakeEcb(answers=range(6, 100))

    manifest = record(fixture_root(tmp_path, CASES), ecb, valid_answers(), eurouter_settings())

    # Every attempt reaches ECB: each pause outlasts the cache's failure backoff.
    assert len(ecb.requests) == 6
    assert len(ecb.sleeps) == 5
    assert all(pause > COLD_FAILURE_BACKOFF_SECONDS for pause in ecb.sleeps)
    assert manifest["run_metadata"]["baseline_publishable"] is True


@pytest.mark.parametrize(
    ("primary", "fallback"),
    [(True, True), (True, False), (False, True)],
    ids=["both", "primary-only", "fallback-only"],
)
def test_without_a_quote_nothing_is_called_or_written(
    tmp_path: Path, primary: bool, fallback: bool
) -> None:
    root = fixture_root(tmp_path, CASES)
    ecb = FakeEcb(answers=range(0))
    transport = valid_answers()

    with pytest.raises(RecorderError, match=r"after 6 attempts \(the log above names each cause\)"):
        record(root, ecb, transport, eurouter_settings(primary=primary, fallback=fallback))

    assert len(ecb.requests) == 6
    assert len(ecb.sleeps) == 5
    assert transport.requests == []
    assert sorted(path.name for path in root.iterdir()) == ["cases"]


def test_a_failed_refresh_keeps_the_quote_for_later_cases(tmp_path: Path) -> None:
    ecb = FakeEcb(answers=range(1, 2))

    class SlowTransport(FakeTransport):
        """Each answer takes longer than the cache's refresh interval."""

        async def complete(self, *args: Any, **kwargs: Any) -> Any:
            ecb.now += REFRESH_INTERVAL_SECONDS
            return await super().complete(*args, **kwargs)

    transport = SlowTransport(valid_answers().outcomes)

    manifest = record(fixture_root(tmp_path, CASES), ecb, transport, eurouter_settings())

    assert len(ecb.requests) == 2
    assert accepted(manifest) == list(CASES)


def test_an_endpoint_without_eur_prices_asks_ecb_nothing(tmp_path: Path) -> None:
    ecb = FakeEcb(answers=range(0))

    manifest = record(fixture_root(tmp_path, CASES), ecb, valid_answers(), settings())

    assert ecb.requests == []
    assert accepted(manifest) == list(CASES)
