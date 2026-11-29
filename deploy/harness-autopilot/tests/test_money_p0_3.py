"""Tests for P0-3: pricing re-evaluation, provider health check, attempt cap, budget hold."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
AUTOPILOT_DIR = Path(__file__).resolve().parents[1]
BACKEND_DIR = REPO_ROOT / "backend"
for p in (str(AUTOPILOT_DIR), str(BACKEND_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

import controller as ctrl  # noqa: E402
from swarmdeck.services import roy_budget, roy_economy  # noqa: E402


def test_apply_pricing_reevaluates_zero_cost_with_tokens():
    now = datetime.now(UTC)
    overrides = {
        "own-qwen/hy4-flash": roy_budget.ModelPrice(Decimal("0"), Decimal("0")),
        "zakapi/gpt-6.2-sol": roy_budget.ModelPrice(Decimal("2.00"), Decimal("10.00")),
    }
    records = [
        # Confirmed free model -> stays 0
        roy_economy.TokenRecord(
            source="opencode", event_key="k1", tokens_in=1000, tokens_out=500,
            observed_at=now, model="own-qwen/hy4-flash", cost_usd=Decimal("0"),
        ),
        # Paid model with false 0 -> re-evaluated with cost_basis='estimated'
        roy_economy.TokenRecord(
            source="opencode", event_key="k2", tokens_in=1_000_000, tokens_out=100_000,
            observed_at=now, model="zakapi/gpt-6.2-sol", cost_usd=Decimal("0"),
        ),
        # Unknown model -> stays None
        roy_economy.TokenRecord(
            source="opencode", event_key="k3", tokens_in=500, tokens_out=100,
            observed_at=now, model="unknown/mystery", cost_usd=None,
        ),
    ]
    priced = roy_budget.apply_pricing(records, overrides)
    assert priced[0].cost_usd == Decimal("0")
    assert priced[1].cost_usd == Decimal("3.000000000000")
    assert priced[1].cost_basis == "estimated"
    assert priced[2].cost_usd is None


def test_recover_states_caps_attempts_and_keeps_holds_terminal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ctrl, "BACKLOG", tmp_path / "backlog.json")
    (tmp_path / "backlog.json").write_text(json.dumps({"packages": []}), encoding="utf-8")

    state = {
        "packages": {
            "P-ENV": {"status": "environment_hold", "last_error": "down"},
            "P-BUD": {"status": "budget_hold", "last_error": "over budget"},
            "P-UNK": {"status": "hold_unknown", "last_error": "no step_finish"},
            "P-REP": {"status": "repair_required", "attempts": 3, "last_error": "failed"},
        }
    }
    pkgs = [{"id": k} for k in state["packages"]]
    ctrl.recover_states(state, pkgs)
    assert state["packages"]["P-ENV"]["status"] == "environment_hold"
    assert state["packages"]["P-BUD"]["status"] == "budget_hold"
    assert state["packages"]["P-UNK"]["status"] == "hold_unknown"
    assert state["packages"]["P-REP"]["status"] == "hold_unknown"


def test_provider_health_check_uses_opencode_config_and_holds_after_3(tmp_path: Path):
    cfg = tmp_path / "opencode.json"
    cfg.write_text(
        json.dumps({"provider": {"zakapi": {"options": {"baseURL": "https://api.zakapi.tech/v1"}}}}),
        encoding="utf-8",
    )
    assert ctrl.provider_base_url("zakapi/hy4-flash", cfg) == "https://api.zakapi.tech/v1"

    state = {}
    for i in range(2):
        ok, _ = ctrl.check_provider_health(state, "zakapi/hy4-flash", cfg, probe_fn=lambda url: False)
        assert ok is False
        assert state["provider_health_failures"] == i + 1
    ok3, msg3 = ctrl.check_provider_health(state, "zakapi/hy4-flash", cfg, probe_fn=lambda url: False)
    assert ok3 is False
    assert msg3.startswith("environment_hold:")


def test_budget_check_blocks_before_popen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(ctrl, "node_busy", lambda: False)
    popen_called = False

    def fake_popen(*args, **kwargs):
        nonlocal popen_called
        popen_called = True
        raise AssertionError("Popen should not be called when budget is exceeded")

    monkeypatch.setattr(ctrl.subprocess, "Popen", fake_popen)
    state = {"budget_usd": 100.0, "cost_usd": 100.5, "packages": {}}
    with pytest.raises(RuntimeError, match="budget_hold:"):
        ctrl.launch({"id": "P-OVER"}, state)
    assert popen_called is False
