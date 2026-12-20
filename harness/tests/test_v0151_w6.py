"""Tests for Sqwidix v0.1.5.1 W6 UI self-test, SSH Takeover, pair links, Adversary/Idle queue, Telegram steering."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from sqwidix.adversary_idle import IdleTaskItem, IdleTaskQueue, run_adversary_check
from sqwidix.host_takeover import PairLinkRegistry, capture_env_snapshot, plan_ssh_takeover
from sqwidix.telegram_steering import (
    TelegramAccessError,
    TelegramSteeringConfig,
    authorize_telegram_command,
)
from sqwidix.ui_selftest import SemanticTargetCache, UiSelfTestConfig


def test_ui_selftest_enforces_workers_one_and_screenshot_diff() -> None:
    cfg = UiSelfTestConfig("e2e/studio-layout.spec.ts")
    assert cfg.build_argv()[-1] == "--workers=1"
    with pytest.raises(ValueError):
        UiSelfTestConfig("e2e/studio-layout.spec.ts", workers=2)

    cache = SemanticTargetCache()
    cache.remember_target("send", "button[aria-label='Send']")
    changed1, _ = cache.check_screenshot_diff("home", b"png-v1")
    changed2, _ = cache.check_screenshot_diff("home", b"png-v1")
    changed3, _ = cache.check_screenshot_diff("home", b"png-v2")
    assert changed1 is False and changed2 is False and changed3 is True


def test_ssh_takeover_fail_closed_and_pair_link_ttl_onetime_revoke() -> None:
    snap = capture_env_snapshot("vps-1", "/srv/app", "Linux", "3.14")
    assert snap.host_id == "vps-1"

    assert plan_ssh_takeover(host_id="vps-1", host_verified=False, tty_available=True)["ok"] is False
    assert plan_ssh_takeover(host_id="vps-1", host_verified=True, tty_available=False)["ok"] is False
    ok_plan = plan_ssh_takeover(host_id="vps-1", host_verified=True, tty_available=True)
    assert ok_plan["ok"] is True and ok_plan["handover_key"] == "ctrl+t"

    reg = PairLinkRegistry()
    lid, token = reg.create(ttl_s=60.0, now_ts=100.0)
    assert reg.consume(lid, "wrong", now_ts=110.0) == (False, "invalid_token")
    assert reg.consume(lid, token, now_ts=110.0) == (True, "ok")
    assert reg.consume(lid, token, now_ts=111.0) == (False, "already_used")

    lid2, token2 = reg.create(ttl_s=10.0, now_ts=100.0)
    assert reg.consume(lid2, token2, now_ts=120.0) == (False, "expired")

    lid3, token3 = reg.create(ttl_s=60.0, now_ts=100.0)
    assert reg.revoke(lid3) is True
    assert reg.consume(lid3, token3, now_ts=105.0) == (False, "revoked")


def test_adversary_mode_and_idle_queue() -> None:
    findings = run_adversary_check("+@pytest.mark.skip\n+TODO: fix", tests_exit_code=1)
    checks = {f.check for f in findings}
    assert {"tests", "skipped_tests", "unresolved_todo"} <= checks

    q = IdleTaskQueue()
    q.enqueue(IdleTaskItem("t1", "lint", "Run lint"))
    assert len(q) == 1
    assert q.dequeue() is not None and len(q) == 0


def test_telegram_steering_allowlist_0600_and_no_permission_bypass(tmp_path: Path) -> None:
    cfg_path = tmp_path / "telegram.json"
    cfg = TelegramSteeringConfig(enabled=True, allowlist_user_ids=frozenset({42}))
    cfg.save(cfg_path)
    assert stat.S_IMODE(os.stat(cfg_path).st_mode) == 0o600
    loaded = TelegramSteeringConfig.load(cfg_path)

    with pytest.raises(TelegramAccessError):
        authorize_telegram_command(TelegramSteeringConfig(enabled=False, allowlist_user_ids=frozenset({42})), 42, "status")
    with pytest.raises(TelegramAccessError):
        authorize_telegram_command(loaded, 999, "status")

    bypass = authorize_telegram_command(loaded, 42, "/approve all")
    assert bypass["ok"] is False and bypass["reason"] == "permission_card_bypass_forbidden"

    ok = authorize_telegram_command(loaded, 42, "/status")
    assert ok["ok"] is True and ok["command"] == "/status"
