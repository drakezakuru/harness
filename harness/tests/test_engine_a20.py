"""A20/0.1.3.1 engine contract: no token ceiling, empty replies are their own class.

Covers the 0.1.4.0 phase A changes:
- P0: ModelConfig carries no engine-default token ceiling; provider_max_output_tokens
  is the honest name for a route that requires the field; [limits].tokens is rejected.
- P1: an empty reply at finish=stop is retried and counted in `empty_replies`,
  never as a protocol error (K2); thinking-only and blocked replies get distinct codes.
- S132-01: invisible content (zero-width, HTML comments) is stripped before the verdict.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from conftest import FakeBridge, FakeModel, act, make_config, make_deps

from sqwidix.config import ConfigError, parse
from sqwidix.loop import EMPTY_REPLY_NUDGE, parse_action, run_task
from sqwidix.model import ModelReply


def _journal(cfg) -> list[dict]:
    rows = []
    for path in sorted((Path(cfg.session.dir)).glob("*/session.jsonl")):
        rows.extend(json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip())
    return rows


def test_config_has_no_engine_token_ceiling() -> None:
    cfg = parse({})
    assert cfg.model.max_output_tokens is None
    assert cfg.model.provider_max_output_tokens is None


def test_provider_cap_is_the_honest_name() -> None:
    cfg = parse({"model": {"provider_max_output_tokens": 32768}})
    assert cfg.model.provider_max_output_tokens == 32768
    assert cfg.model.max_output_tokens is None
    with pytest.raises(ConfigError, match="provider_max_output_tokens"):
        parse({"model": {"max_output_tokens": 16384, "provider_max_output_tokens": 32768}})


def test_token_budget_config_is_rejected_with_a20() -> None:
    with pytest.raises(ConfigError, match="A20"):
        parse({"limits": {"tokens": 100}})


def test_jev_mode_is_off_by_default_and_validated() -> None:
    assert parse({}).jev.mode == "off"
    assert parse({"jev": {"mode": "on"}}).jev.mode == "on"
    with pytest.raises(ConfigError, match="mode"):
        parse({"jev": {"mode": "sometimes"}})


def test_protocol_error_threshold_is_configurable() -> None:
    assert parse({}).limits.protocol_errors == 5
    assert parse({"limits": {"protocol_errors": 3}}).limits.protocol_errors == 3
    with pytest.raises(ConfigError, match="protocol_errors"):
        parse({"limits": {"protocol_errors": 2}})


def test_empty_reply_is_retried_without_k2_penalty(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    model = FakeModel([
        ModelReply("", 10, 0, finish_reason="stop"),
        act("finish", summary="done"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "work", "s1")
    assert report.stop_reason == "finish"
    assert report.empty_replies == 1
    assert len(model.calls) == 2
    kinds = [row.get("kind") for row in _journal(cfg)]
    assert "empty_reply" in kinds and "protocol_error" not in kinds


def test_empty_reply_after_retries_is_model_error_not_protocol(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, model={"empty_retries": 0})
    model = FakeModel([ModelReply("", 10, 0, finish_reason="stop")])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "work", "s1")
    assert report.stop_reason == "model_error"
    assert report.empty_replies == 1
    assert len(model.calls) == 1
    kinds = [row.get("kind") for row in _journal(cfg)]
    assert "empty_reply" in kinds and "protocol_error" not in kinds


def test_thinking_only_reply_is_an_empty_reply(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    model = FakeModel([
        ModelReply("<think>only reasoning</think>", 10, 0, finish_reason="stop"),
        act("finish", summary="done"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "work", "s1")
    assert report.stop_reason == "finish"
    codes = [row.get("code") for row in _journal(cfg) if row.get("kind") == "empty_reply"]
    assert codes == ["thinking_only"]


def test_blocked_finish_reason_gets_its_own_protocol_code(tmp_path: Path) -> None:
    cfg = make_config(tmp_path)
    model = FakeModel([
        ModelReply("", 10, 0, finish_reason="content_filter"),
        act("finish", summary="done"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    report = run_task(cfg, deps, "work", "s1")
    assert report.stop_reason == "finish"
    codes = [row.get("code") for row in _journal(cfg) if row.get("kind") == "protocol_error"]
    assert codes == ["blocked_by_finish_reason"]
    assert report.empty_replies == 0


def test_empty_nudge_is_opt_in(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, model={"empty_nudge": True})
    model = FakeModel([
        ModelReply("", 10, 0, finish_reason="stop"),
        act("finish", summary="done"),
    ])
    deps, _ = make_deps(model, FakeBridge())
    run_task(cfg, deps, "work", "s1")
    second = model.calls[1]
    assert any(m.get("content") == EMPTY_REPLY_NUDGE for m in second)


def test_invisible_content_is_stripped_before_the_empty_verdict() -> None:
    with pytest.raises(Exception) as excinfo:
        parse_action("\u200b\u200b<!-- note -->\ufeff")
    assert getattr(excinfo.value, "code", "") == "empty_final"


def test_report_carries_jev_off_fact(tmp_path: Path) -> None:
    """S133-15: JEV off is an owner decision and must be visible in the report."""
    cfg = make_config(tmp_path)
    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
    report = run_task(cfg, deps, "work", "s1")
    assert report.jev_off is True
    row = next(row for row in _journal(cfg) if row.get("kind") == "report")
    assert row["jev_off"] is True


def test_report_has_no_jev_off_fact_when_gate_is_on(tmp_path: Path) -> None:
    cfg = make_config(tmp_path, jev={"mode": "on"})
    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
    assert run_task(cfg, deps, "work", "s1").jev_off is False
