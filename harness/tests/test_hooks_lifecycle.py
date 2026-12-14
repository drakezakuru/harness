from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

import pytest

from sqwidix.hooks import CLOSE_HOOK_BUDGET_MS, VALID_HOOK_EVENTS, HookEngine, verify_hook_trust


def test_all_14_events_registered_and_http_hooks_rejected_per_d28() -> None:
    assert len(VALID_HOOK_EVENTS) == 14
    assert "Interrupt" in VALID_HOOK_EVENTS
    assert "PermissionResult" in VALID_HOOK_EVENTS
    eng = HookEngine(install_loop_guard=False)
    for ev in VALID_HOOK_EVENTS:
        eng.register(ev, f"h-{ev}", handler=lambda p, e=ev: {"additionalContext": f"seen:{e}"})
        res = eng.dispatch(ev, {"tool_name": "read", "agent_id": "root"})
        assert res.allow is True
        assert f"seen:{ev}" in res.additional_context

    with pytest.raises(ValueError, match="D28"):
        eng.register("PreToolUse", "bad-http", url="https://example.invalid/hook")


def test_exit_2_block_sha256_trust_and_fail_closed(tmp_path: Path) -> None:
    script = tmp_path / "hook.py"
    script.write_text("import sys; sys.stderr.write('blocked'); sys.exit(2)\n", encoding="utf-8")
    digest = hashlib.sha256(script.read_bytes()).hexdigest()
    assert verify_hook_trust(script, digest) == digest

    eng = HookEngine(install_loop_guard=False)
    eng.register(
        "PreToolUse",
        "exit2-blocker",
        matcher="write",
        command=[sys.executable, str(script)],
        expected_sha256=digest,
        script_path=script,
    )
    res = eng.dispatch("PreToolUse", {"tool_name": "write"})
    assert res.allow is False
    assert res.decision == "deny"
    assert "blocked" in res.reason

    # Tamper after trust -> fail-closed
    script.write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    res_tampered = eng.dispatch("PreToolUse", {"tool_name": "write"})
    assert res_tampered.allow is False
    assert "untrusted hook" in res_tampered.reason

    # Clean env strips secrets
    os.environ["HARNESS_OWNER_PASSWORD"] = "super-secret-password"
    try:
        env_check = tmp_path / "env_hook.py"
        env_check.write_text(
            "import os, sys; sys.exit(2 if 'HARNESS_OWNER_PASSWORD' in os.environ else 0)\n",
            encoding="utf-8",
        )
        eng2 = HookEngine(install_loop_guard=False)
        eng2.register("SessionStart", "env-clean", command=[sys.executable, str(env_check)])
        assert eng2.dispatch("SessionStart", {}).allow is True
    finally:
        os.environ.pop("HARNESS_OWNER_PASSWORD", None)


def test_stop_cap_isolated_per_agent_and_5000ms_close_budget() -> None:
    eng = HookEngine(install_loop_guard=False, stop_cap=2)
    eng.register("Stop", "blocker", handler=lambda p: {"decision": "block", "reason": "keep checking"})

    assert eng.dispatch("Stop", {"agent_id": "child-a"}).allow is False
    assert eng.dispatch("Stop", {"agent_id": "child-a"}).allow is False
    # Cap exceeded for child-a, while child-b starts cleanly at 0
    assert eng.dispatch("Stop", {"agent_id": "child-a"}).allow is True
    assert eng.dispatch("Stop", {"agent_id": "child-b"}).allow is False

    # Close budget enforcement (5000 ms) using fake monotonic clock
    ticks = [0.0, 2.0, 5.1]
    idx = [0]

    def fake_clock() -> float:
        val = ticks[min(idx[0], len(ticks) - 1)]
        idx[0] += 1
        return val

    called: list[str] = []
    eng_close = HookEngine(install_loop_guard=False)
    eng_close.register("SessionEnd", "first", handler=lambda p: (called.append("first"), {"additionalContext": "first"})[1])
    eng_close.register("SessionEnd", "second", handler=lambda p: (called.append("second"), {"additionalContext": "second"})[1])
    res = eng_close.dispatch_with_budget("SessionEnd", {}, budget_ms=CLOSE_HOOK_BUDGET_MS, clock=fake_clock)
    assert called == ["first"]
    assert "budget exhausted" in res.additional_context
