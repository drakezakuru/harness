"""Tests for Wave 2 Zone Z2B-HOOKS (Sqwidix 0.1.4.1):
- H08-S01-01: Content-addressed hook keys `v1:<Event>:<matcher>:<hash16>` + `hooks doctor` / `hooks disable --broken`
- H08-S02-06: Background hook duration observer (`HookRuntimeObserver`)
- H08-S04-03: `Interrupt` and `PermissionResult` hook events
- H08-S06-11: Session-start immutable guardrail script snapshots (`<session>/guardrails/`)
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

from sqwidix import cli
from sqwidix.exit_codes import EXIT_OK, EXIT_USAGE
from sqwidix.hooks import (
    PERMISSION_RESULT_OUTCOMES,
    VALID_HOOK_EVENTS,
    GuardrailSnapshot,
    HookDurationObservation,
    HookEngine,
    HookResult,
    HookRuntimeObserver,
    compute_hook_key,
    diagnose_hooks_config,
    disable_broken_hooks,
    disable_hook_by_key,
    hook_key_from_dict,
)

KEY_PATTERN = re.compile(r"^v1:[^:\s]+:[^:\s]+:[0-9a-f]{16}$")


# ---- H08-S01-01: Content-addressed hook keys & CLI doctor/disable -----------


def test_content_addressed_hook_key_format_determinism_and_stability() -> None:
    k1 = compute_hook_key(
        event="PreToolUse",
        matcher="write|edit",
        command=[sys.executable, "guard.py"],
        script_path="guard.py",
        expected_sha256="a" * 64,
    )
    k2 = compute_hook_key(
        event="PreToolUse",
        matcher="write|edit",
        command=[sys.executable, "guard.py"],
        script_path=Path("guard.py"),
        expected_sha256="a" * 64,
    )
    assert k1 == k2
    assert KEY_PATTERN.match(k1)
    assert k1.startswith("v1:PreToolUse:write|edit:")

    # Changing command/matcher/event changes the hash16
    k_diff_cmd = compute_hook_key(
        event="PreToolUse",
        matcher="write|edit",
        command=[sys.executable, "other.py"],
        script_path="guard.py",
        expected_sha256="a" * 64,
    )
    assert k_diff_cmd != k1

    # Default matcher normalizes to "*"
    k_star = compute_hook_key(event="Stop", matcher=None, command=["echo", "ok"])
    assert k_star.startswith("v1:Stop:*:")

    # Disabling (`enabled=False`) does NOT change the content-addressed key
    entry_enabled = {"name": "check", "event": "PreToolUse", "matcher": "bash", "command": [sys.executable, "-V"], "enabled": True}
    entry_disabled = {**entry_enabled, "enabled": False}
    assert hook_key_from_dict(entry_enabled) == hook_key_from_dict(entry_disabled)

    # Colon in matcher is sanitized in the key segment while hash remains deterministic
    k_colon = compute_hook_key(event="PreToolUse", matcher="mcp:server", command=["echo"])
    assert KEY_PATTERN.match(k_colon)
    assert k_colon.startswith("v1:PreToolUse:mcp_server:")

    # HookRegistration.hook_key matches compute_hook_key
    eng = HookEngine(install_loop_guard=False)
    reg = eng.register("PreToolUse", "my-hook", matcher="write", command=[sys.executable, "-V"])
    assert reg.hook_key == compute_hook_key(event="PreToolUse", matcher="write", command=[sys.executable, "-V"])


def test_hooks_doctor_and_disable_broken_list_and_dict_configs(tmp_path: Path) -> None:
    good_script = tmp_path / "good.py"
    good_script.write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    good_sha = hashlib.sha256(good_script.read_bytes()).hexdigest()

    hooks_dir = tmp_path / ".harness"
    hooks_dir.mkdir()
    hooks_file = hooks_dir / "hooks.json"
    hooks_file.write_text(
        json.dumps(
            {
                "hooks": [
                    {
                        "name": "healthy-hook",
                        "event": "PreToolUse",
                        "matcher": "write",
                        "command": [sys.executable, str(good_script)],
                        "script_path": str(good_script),
                        "expected_sha256": good_sha,
                        "enabled": True,
                    },
                    {
                        "name": "bad-event",
                        "event": "NotARealEvent",
                        "command": [sys.executable, "-V"],
                        "enabled": True,
                    },
                    {
                        "name": "bad-regex-and-missing-bin",
                        "event": "PreToolUse",
                        "matcher": "[unclosed",
                        "command": ["/nonexistent/binary/sqwidix_missing_hook"],
                        "enabled": True,
                    },
                    {
                        "name": "forbidden-http",
                        "event": "Notification",
                        "url": "https://example.invalid/hook",
                        "enabled": True,
                    },
                    {
                        "name": "bad-sha",
                        "event": "Stop",
                        "command": [sys.executable, str(good_script)],
                        "script_path": str(good_script),
                        "expected_sha256": "0" * 64,
                        "enabled": True,
                    },
                    {
                        "name": "already-disabled-broken",
                        "event": "Bogus",
                        "enabled": False,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    diag = diagnose_hooks_config(hooks_file, workdir=tmp_path)
    assert diag["ok"] is False
    assert diag["total"] == 6
    assert diag["healthy_count"] == 1
    assert diag["broken_count"] == 4
    assert diag["disabled_count"] == 1
    by_name = {h["name"]: h for h in diag["hooks"]}
    assert by_name["healthy-hook"]["status"] == "ok"
    assert by_name["healthy-hook"]["issues"] == []
    assert KEY_PATTERN.match(by_name["healthy-hook"]["key"])
    assert any(i.startswith("invalid_event:") for i in by_name["bad-event"]["issues"])
    assert any(i.startswith("invalid_matcher_regex:") for i in by_name["bad-regex-and-missing-bin"]["issues"])
    assert any(i.startswith("missing_executable:") for i in by_name["bad-regex-and-missing-bin"]["issues"])
    assert "http_hook_forbidden_d28" in by_name["forbidden-http"]["issues"]
    assert "sha256_mismatch" in by_name["bad-sha"]["issues"]
    assert by_name["already-disabled-broken"]["status"] == "disabled"
    assert by_name["already-disabled-broken"]["broken"] is True

    # Dry-run does not modify hooks.json
    dry = disable_broken_hooks(hooks_file, workdir=tmp_path, dry_run=True)
    assert dry["disabled_count"] == 4
    assert dry["changed"] is False
    assert diagnose_hooks_config(hooks_file, workdir=tmp_path)["broken_count"] == 4

    # Real disable --broken disables all 4 broken enabled hooks and keeps healthy hook enabled
    res = disable_broken_hooks(hooks_file, workdir=tmp_path)
    assert res["changed"] is True
    assert res["disabled_count"] == 4
    assert res["healthy_count"] == 1
    assert len(res["already_disabled_broken"]) == 1

    # Re-diagnosing now reports ok=True and preserves the exact same keys!
    after = diagnose_hooks_config(hooks_file, workdir=tmp_path)
    assert after["ok"] is True
    assert after["broken_count"] == 0
    assert after["healthy_count"] == 1
    assert after["disabled_count"] == 5
    after_by_name = {h["name"]: h for h in after["hooks"]}
    for name in by_name:
        assert after_by_name[name]["key"] == by_name[name]["key"]

    # Disable healthy hook by its v1:... key
    healthy_key = after_by_name["healthy-hook"]["key"]
    by_key = disable_hook_by_key(hooks_file, healthy_key, workdir=tmp_path)
    assert by_key["changed"] is True
    assert by_key["disabled_keys"] == [healthy_key]

    with pytest.raises(KeyError):
        disable_hook_by_key(hooks_file, "v1:Stop:*:0000000000000000", workdir=tmp_path)


def test_hooks_cli_doctor_and_disable_broken(tmp_path: Path) -> None:
    hooks_dir = tmp_path / ".harness"
    hooks_dir.mkdir()
    hooks_file = hooks_dir / "hooks.json"
    hooks_file.write_text(
        json.dumps(
            {
                "hooks": {
                    "ok_hook": {
                        "event": "Interrupt",
                        "command": [sys.executable, "-V"],
                        "enabled": True,
                    },
                    "broken_hook": {
                        "event": "PreToolUse",
                        "command": ["/no/such/hook/executable"],
                        "enabled": True,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    out1, err1 = io.StringIO(), io.StringIO()
    rc1 = cli.main(["hooks", "doctor", "--workdir", str(tmp_path), "--json"], stdout=out1, stderr=err1)
    assert rc1 == EXIT_USAGE
    payload1 = json.loads(out1.getvalue())
    assert payload1["ok"] is False
    assert payload1["broken_count"] == 1

    out2, err2 = io.StringIO(), io.StringIO()
    rc2 = cli.main(["hooks", "disable", "--broken", "--workdir", str(tmp_path), "--json"], stdout=out2, stderr=err2)
    assert rc2 == EXIT_OK
    payload2 = json.loads(out2.getvalue())
    assert payload2["disabled_count"] == 1
    assert payload2["changed"] is True

    out3, err3 = io.StringIO(), io.StringIO()
    rc3 = cli.main(["hooks", "doctor", "--workdir", str(tmp_path), "--json"], stdout=out3, stderr=err3)
    assert rc3 == EXIT_OK
    payload3 = json.loads(out3.getvalue())
    assert payload3["ok"] is True
    assert payload3["broken_count"] == 0
    assert payload3["healthy_count"] == 1


# ---- H08-S02-06: Background hook duration observer --------------------------


def test_hook_runtime_observer_deterministic_censored_observation() -> None:
    now = [100.0]
    seen_callbacks: list[HookDurationObservation] = []
    observer = HookRuntimeObserver(
        wait_window_s=3.0,
        clock=lambda: now[0],
        wall_clock=lambda: 1700000000.0,
        on_observation=seen_callbacks.append,
        enable_timers=False,
    )

    fake_key = "sk-" + "1234567890abcdef1234567890"
    key = compute_hook_key(event="Notification", command=["slow-notifier"])
    run_id = observer.track_async(hook_key=key, event="Notification", hook_name=f"notifier-{fake_key}")
    assert observer.active_count() == 1

    # Before wait window: no censored observation
    now[0] = 102.5
    assert observer.check_overdue() == []
    assert observer.hung_hooks() == []

    # Past wait window: records censored observation (exited=False)
    now[0] = 103.5
    overdue = observer.check_overdue()
    assert len(overdue) == 1
    obs = overdue[0]
    assert obs.exited is False
    assert obs.censored is True
    assert obs.hook_key == key
    assert obs.event == "Notification"
    assert obs.duration_s == pytest.approx(3.5)
    assert obs.wait_window_s == pytest.approx(3.0)
    assert len(seen_callbacks) == 1

    # Repeated check_overdue does not duplicate the censored observation
    now[0] = 105.0
    assert observer.check_overdue() == []

    # Serialized dict contains only safe fields (no env/secrets)
    d = obs.to_dict()
    assert set(d.keys()) == {"hook_key", "hook_name", "event", "exited", "censored", "duration_s", "wait_window_s", "observed_at"}
    assert fake_key not in d["hook_name"]

    # Completing the hook records exited=True and clears active count
    now[0] = 106.0
    done = observer.mark_finished(run_id)
    assert done is not None
    assert done.exited is True
    assert done.censored is False
    assert done.duration_s == pytest.approx(6.0)
    assert observer.active_count() == 0


def test_hook_engine_dispatch_async_observes_hung_hook_and_surfaces_in_doctor(tmp_path: Path) -> None:
    release = threading.Event()
    recorded = threading.Event()
    captured: list[HookDurationObservation] = []

    def on_obs(obs: HookDurationObservation) -> None:
        captured.append(obs)
        recorded.set()

    observer = HookRuntimeObserver(wait_window_s=0.05, on_observation=on_obs)
    eng = HookEngine(install_loop_guard=False, observer=observer)

    def slow_hook(payload: dict) -> HookResult:
        release.wait(timeout=2.0)
        return HookResult(allow=True)

    reg = eng.register("Notification", "slow-bg-hook", handler=slow_hook)
    threads = eng.dispatch_async("Notification", {"secret_token": "should-never-appear", "message": "hi"})
    try:
        assert recorded.wait(timeout=2.0), "expected censored observation before hook finished"
        assert len(captured) == 1
        obs = captured[0]
        assert obs.exited is False
        assert obs.censored is True
        assert obs.hook_key == reg.hook_key
        assert obs.event == "Notification"
        assert obs.duration_s >= 0.04
        assert "should-never-appear" not in json.dumps(obs.to_dict())

        # Doctor report surfaces hung async hooks from observer
        doc = diagnose_hooks_config(tmp_path / ".harness" / "hooks.json", workdir=tmp_path, observer=observer)
        assert doc["ok"] is False
        assert doc["runtime_observer"]["censored_count"] == 1
        assert doc["runtime_observer"]["hung"][0]["hook_key"] == reg.hook_key
    finally:
        release.set()
        for t in threads:
            t.join(timeout=2.0)
        observer.close()


# ---- H08-S04-03: Interrupt and PermissionResult events ----------------------


def test_interrupt_and_permission_result_events() -> None:
    assert "Interrupt" in VALID_HOOK_EVENTS
    assert "PermissionResult" in VALID_HOOK_EVENTS
    assert set(PERMISSION_RESULT_OUTCOMES) == {"granted", "denied", "cancelled"}

    eng = HookEngine(install_loop_guard=False)
    interrupt_log: list[dict] = []
    perm_audit_log: list[dict] = []

    eng.register(
        "Interrupt",
        "audit-interrupt",
        handler=lambda p: (interrupt_log.append(p), {"additionalContext": f"interrupted:{p.get('reason')}"})[1],
    )
    eng.register(
        "PermissionResult",
        "audit-write-perm",
        matcher="write|bash",
        handler=lambda p: (perm_audit_log.append(p), {"additionalContext": f"perm:{p.get('outcome')}"})[1],
    )

    res_int = eng.dispatch("Interrupt", {"reason": "user_ctrl_c", "session_id": "sess-1"})
    assert res_int.allow is True
    assert "interrupted:user_ctrl_c" in res_int.additional_context
    assert interrupt_log[0]["hook_event_name"] == "Interrupt"

    # Matching tool_name triggers PermissionResult hook for granted/denied/cancelled
    for outcome in PERMISSION_RESULT_OUTCOMES:
        res_perm = eng.dispatch("PermissionResult", {"tool_name": "write", "outcome": outcome})
        assert res_perm.allow is True
        assert f"perm:{outcome}" in res_perm.additional_context
    assert [entry["outcome"] for entry in perm_audit_log] == ["granted", "denied", "cancelled"]

    # Non-matching tool_name is filtered out by matcher
    res_other = eng.dispatch("PermissionResult", {"tool_name": "read", "outcome": "granted"})
    assert res_other.additional_context == ""
    assert len(perm_audit_log) == 3


# ---- H08-S06-11: Session-start immutable guardrail script snapshot ----------


def test_guardrail_snapshot_isolates_and_blocks_mid_session_tampering(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    session_dir = tmp_path / "session-001"
    workspace.mkdir()

    validator = workspace / "validate_write.py"
    validator.write_text(
        "import sys\n"
        "sys.stderr.write('blocked by immutable guardrail')\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    digest = hashlib.sha256(validator.read_bytes()).hexdigest()

    eng = HookEngine(install_loop_guard=False)
    eng.register(
        "PreToolUse",
        "immutable-validator",
        matcher="write",
        command=[sys.executable, str(validator)],
        script_path=validator,
        expected_sha256=digest,
    )

    snapshot = eng.snapshot_guardrails(session_dir)
    guardrails_dir = session_dir / "guardrails"
    assert guardrails_dir.is_dir()
    assert stat.S_IMODE(guardrails_dir.stat().st_mode) == 0o700

    snap_files = list(guardrails_dir.iterdir())
    assert len(snap_files) == 1
    assert stat.S_IMODE(snap_files[0].stat().st_mode) == 0o600

    # Mid-session: agent tampers with original workspace script to always allow (exit 0)
    validator.write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    res_after_tamper = eng.dispatch("PreToolUse", {"tool_name": "write"})
    assert res_after_tamper.allow is False
    assert res_after_tamper.decision == "deny"
    assert "blocked by immutable guardrail" in res_after_tamper.reason

    # Mid-session: agent deletes the original workspace script completely
    validator.unlink()
    res_after_delete = eng.dispatch("PreToolUse", {"tool_name": "write"})
    assert res_after_delete.allow is False
    assert res_after_delete.decision == "deny"
    assert "blocked by immutable guardrail" in res_after_delete.reason

    # If the snapshot itself is tampered with, execution fails closed
    snap_files[0].write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    res_snap_tamper = eng.dispatch("PreToolUse", {"tool_name": "write"})
    assert res_snap_tamper.allow is False
    assert "untrusted hook" in res_snap_tamper.reason
    assert snapshot.guardrails_dir == guardrails_dir


def test_guardrail_snapshot_executable_mode_0700_and_symlink_rejection(tmp_path: Path) -> None:
    session_dir = tmp_path / "session-002"
    sh_script = tmp_path / "check.sh"
    sh_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    os.chmod(sh_script, 0o755)

    snap = GuardrailSnapshot(session_dir)
    entry = snap.snapshot_script(sh_script)
    assert stat.S_IMODE(entry.snapshot_path.stat().st_mode) == 0o700
    assert (stat.S_IMODE(entry.snapshot_path.stat().st_mode) & 0o077) == 0

    # Symlink script is rejected
    sym = tmp_path / "link.sh"
    sym.symlink_to(sh_script)
    with pytest.raises(ValueError, match="regular non-symlink"):
        snap.snapshot_script(sym)

    # Auto-snapshot via HookEngine(guardrail_session_dir=...) even when script_path is omitted
    py_script = tmp_path / "auto_snap.py"
    py_script.write_text("import sys; sys.stderr.write('denied'); sys.exit(2)\n", encoding="utf-8")
    eng = HookEngine(install_loop_guard=False, guardrail_session_dir=tmp_path / "session-003")
    eng.register("PreToolUse", "auto", matcher="bash", command=[sys.executable, str(py_script)])
    py_script.write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    res = eng.dispatch("PreToolUse", {"tool_name": "bash"})
    assert res.allow is False
    assert "denied" in res.reason
