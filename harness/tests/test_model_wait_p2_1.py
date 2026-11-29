"""Tests for P2-1: bounded wait-and-retry when both primary and fallback models fail."""

from __future__ import annotations

import pytest

from harness.config import ModelConfig
from harness.model import FallbackModel, ModelError, ModelReply, ModelUnavailable


def _cfg(name: str) -> ModelConfig:
    return ModelConfig(base_url=f"http://127.0.0.1:9999/{name}", model=name, key_file=None)


def test_wait_window_recovers_when_both_routes_temporarily_down(monkeypatch: pytest.MonkeyPatch):
    now = {"t": 0.0}
    calls = {"a": 0, "b": 0}

    def fake_sleep(dt: float) -> None:
        now["t"] += dt

    fm = FallbackModel(
        _cfg("a"), _cfg("b"),
        wait_window_s=10.0, retry_delay_s=2.0, sleep=fake_sleep, clock=lambda: now["t"],
    )

    def comp_a(msgs, *args):
        calls["a"] += 1
        raise ModelUnavailable(usage_uncertain=False)

    def comp_b(msgs, *args):
        calls["b"] += 1
        if calls["b"] < 3:
            raise ModelUnavailable(usage_uncertain=False)
        return ModelReply(text='{"action":"finish","params":{"summary":"ok"}}')

    monkeypatch.setattr(fm._routes[0][0], "complete", comp_a)
    monkeypatch.setattr(fm._routes[1][0], "complete", comp_b)

    reply = fm.complete_step([{"role": "user", "content": "hi"}], remaining=None, require_known_usage=False)
    assert "finish" in reply.text
    assert reply.used_fallback is True
    assert calls["b"] == 3


def test_wait_window_stops_on_auth_error_cancel_and_strict_budget(monkeypatch: pytest.MonkeyPatch):
    now = {"t": 0.0}
    fm = FallbackModel(
        _cfg("a"), _cfg("b"),
        wait_window_s=10.0, retry_delay_s=2.0, sleep=lambda dt: now.__setitem__("t", now["t"] + dt), clock=lambda: now["t"],
    )

    # 1. Auth error (ModelError 401/403) does not retry
    monkeypatch.setattr(fm._routes[0][0], "complete", lambda *a: (_ for _ in ()).throw(ModelError("HTTP 401")))
    with pytest.raises(ModelError, match="401"):
        fm.complete_step([], remaining=None, require_known_usage=False)

    # 2. usage_uncertain under strict budget stops immediately
    monkeypatch.setattr(fm._routes[0][0], "complete", lambda *a: (_ for _ in ()).throw(ModelUnavailable(usage_uncertain=True)))
    with pytest.raises(ModelUnavailable):
        fm.complete_step([], remaining=None, require_known_usage=True)

    # 3. Cancelled during pause stops wait_until_ready
    monkeypatch.setattr(fm._routes[0][0], "check", lambda: False)
    monkeypatch.setattr(fm._routes[1][0], "check", lambda: False)
    assert fm.wait_until_ready(cancelled=lambda: True) is False
