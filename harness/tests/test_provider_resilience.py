"""Tests for `ResilientModel`, backoff+jitter, `CircuitBreaker`, non-sticky fallback & Not-tracked (`LIF-08`)."""

from __future__ import annotations

import pytest

from conftest import FakeModel
from harness.config import ModelConfig
from harness.model import (
    CircuitBreaker,
    FallbackRoute,
    ModelError,
    ModelReply,
    ModelUnavailable,
    ResilientModel,
)


def test_retries_backoff_jitter_non_sticky_fallback_and_not_tracked() -> None:
    events: list[dict] = []
    sleeps: list[float] = []
    primary_calls = [0]

    class FlakyPrimary(FakeModel):
        def complete(self, messages):
            primary_calls[0] += 1
            if primary_calls[0] <= 4:
                raise ModelUnavailable(usage_uncertain=False)
            return ModelReply("back on primary", 10, 5, usage_known=True)

    fb_model = FakeModel([ModelReply("from fallback", 4, 6, usage_known=True)])
    # Primary price 0.0 => Not tracked (`tracked=False`, `usd=None`), fallback priced => tracked=True
    p_cfg = ModelConfig(base_url="http://127.0.0.1:1/v1", model="primary-zero", input_usd_per_mtok=0.0, output_usd_per_mtok=0.0)
    f_cfg = ModelConfig(base_url="http://127.0.0.1:2/v1", model="backup-paid", input_usd_per_mtok=10.0, output_usd_per_mtok=20.0)

    rm = ResilientModel(
        FlakyPrimary([]),
        p_cfg,
        fallbacks=[FallbackRoute(fb_model, f_cfg, "backup-paid", owner_approved=True)],
        max_retries=2,
        base_delay_s=0.1,
        sleep=sleeps.append,
        rand=lambda: 0.5,
        circuit_breaker=CircuitBreaker(failure_threshold=10),
        on_event=events.append,
    )

    # First call fails primary 3 times -> 2 retries with jittered delays, then uses fallback (non-sticky!)
    r1 = rm.complete([{"role": "user", "content": "hi"}])
    assert r1.used_fallback is True and r1.text == "from fallback"
    assert sleeps == [pytest.approx(0.05), pytest.approx(0.1)]
    assert any(e["event"] == "provider.retry" for e in events)
    assert any(e["event"] == "provider.fallback" and e["owner_approved"] is True for e in events)

    # Second call MUST still try primary first (non-sticky!), fails once (call #4), retries once (#5), succeeds!
    r2 = rm.complete([{"role": "user", "content": "hi2"}])
    assert r2.used_fallback is False and r2.text == "back on primary"
    assert r2.model_cost_usd is None  # 0.0 -> Not tracked, NEVER free 0.0
    usage_events = [e for e in events if e["event"] == "usage"]
    assert usage_events[-1]["tracked"] is False and usage_events[-1]["usd"] is None
    assert rm.models_used == ["backup-paid", "primary-zero"]


def test_circuit_breaker_opens_and_fails_closed() -> None:
    t = [0.0]
    cb = CircuitBreaker(failure_threshold=2, cooldown_s=30.0, clock=lambda: t[0])

    class DeadModel(FakeModel):
        def complete(self, messages):
            raise ModelUnavailable(usage_uncertain=False)

    rm = ResilientModel(
        DeadModel([]),
        ModelConfig(model="m1"),
        max_retries=1,
        base_delay_s=0.0,
        sleep=lambda _d: None,
        circuit_breaker=cb,
    )
    with pytest.raises(ModelError, match="provider_circuit_open"):
        rm.complete([])
    assert cb.is_open is True
