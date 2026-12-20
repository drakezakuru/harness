"""Tests for Sqwidix v0.1.5.0 W2: remote_mode hardening, zone_merge gates, profiles, Reviewer, worktree gates."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from sqwidix.bugfix_spec import build_bugfix_spec
from sqwidix.delta_review import DeltaReviewTracker, build_reviewer_context, classify_failure
from sqwidix.edit_memory import OwnerEditMemory
from sqwidix.manifest_lock import update_manifest_atomic
from sqwidix.midflight_steer import MidFlightSteerQueue
from sqwidix.plan_gate import EditablePlanGate
from sqwidix.plugin_fallback import load_plugins_safe
from sqwidix.host_mode_bridge import check_remote_outbound_host, strip_sensitive_remote_env
from sqwidix.trajectory_inspector import TrajectoryInspector, run_stateless_bash
from sqwidix.work_profiles import resolve_work_profile
from sqwidix.worktree_gate import GateStepResult, build_step_commit_argv, evaluate_worktree_gate
from sqwidix.zone_merge import (
    check_merge_gates,
    scan_diff_for_secrets,
    validate_owned_paths_fail_closed,
)
from harness_remote.remote_mode import (
    RemoteModeConfig,
    RemoteModeController,
    RemoteModeError,
    SecretScope,
    check_outbound_host,
    filter_sensitive_env,
    validate_timeout_s,
)


def test_remote_mode_secret_scope_outbound_allowlist_and_env_filter() -> None:
    scope = SecretScope(host_id="vps-1", zones=frozenset({"api"}))
    assert scope.allows("vps-1", "api") is True
    assert scope.allows("vps-1", "ui") is False
    assert scope.allows("vps-2", "api") is False

    # Metadata endpoints ALWAYS blocked even if listed in allowlist
    assert check_outbound_host("http://169.254.169.254/latest/meta-data", allowlist={"169.254.169.254"}) == (False, "blocked_host")
    assert check_outbound_host("http://metadata.google.internal/computeMetadata/v1", allowlist={"metadata.google.internal"}) == (False, "blocked_host")
    assert check_outbound_host("https://api.example.com/v1", allowlist={"api.example.com"}) == (True, None)
    assert check_outbound_host("https://evil.example.org", allowlist={"api.example.com"}) == (False, "blocked_host")
    assert check_remote_outbound_host("http://169.254.169.254", allowlist=set()) == (False, "blocked_host")

    cleaned = filter_sensitive_env({
        "PATH": "/usr/bin",
        "HTTPS_PROXY": "http://bad:8080",
        "NODE_TLS_REJECT_UNAUTHORIZED": "0",
        "LD_PRELOAD": "/tmp/evil.so",
    })
    assert cleaned == {"PATH": "/usr/bin"}
    assert "HTTPS_PROXY" not in strip_sensitive_remote_env({"HTTPS_PROXY": "x", "HOME": "/h"})

    assert validate_timeout_s(30.0) == 30.0
    with pytest.raises(RemoteModeError):
        validate_timeout_s(0)
    with pytest.raises(RemoteModeError):
        validate_timeout_s(9999)

    ctrl = RemoteModeController(RemoteModeConfig(enabled=False), owner_secret_token="tok")
    with pytest.raises(RemoteModeError):
        ctrl.start(confirmation_token="tok")


def test_zone_merge_secret_scan_protected_and_owned_paths() -> None:
    leaked_diff = "+API" + "_KEY = 'sk-" + "abcdefghijklmnopqrstuvwxyz123456'\n"
    assert scan_diff_for_secrets(leaked_diff) == (False, "blocked_secret")
    assert check_merge_gates(diff_text=leaked_diff) == (False, "blocked_secret")
    assert check_merge_gates(diff_text="+ok = 1\n", touches_protected=True, protected_confirmed=False) == (False, "protected_unconfirmed")
    assert check_merge_gates(diff_text="+ok = 1\n", touches_protected=True, protected_confirmed=True) == (True, None)

    assert validate_owned_paths_fail_closed([["a/"], ["b/"]]) == (True, None)
    assert validate_owned_paths_fail_closed([[]])[0] is False
    assert validate_owned_paths_fail_closed([["a/file.py"], ["a/"]])[0] is False
    assert validate_owned_paths_fail_closed([["../escape.py"]])[0] is False


def test_work_profiles_and_delta_review_taxonomy() -> None:
    assert resolve_work_profile("flash").skip_repo_wide_audit is True
    assert resolve_work_profile("cardinal").require_root_cause is True
    assert resolve_work_profile("persistent").background_reviewer is True
    assert resolve_work_profile("crash test").adversarial_checks is True
    with pytest.raises(ValueError):
        resolve_work_profile("unknown")

    tracker = DeltaReviewTracker()
    assert tracker.compute_delta({"a.py": "v1", "b.py": "v1"}) == ["a.py", "b.py"]
    assert tracker.compute_delta({"a.py": "v1", "b.py": "v2"}) == ["b.py"]

    assert classify_failure("+    assert True\n") == "reward-hacking"
    assert classify_failure("+    x = 1\n", "ConnectionRefusedError: down") == "environment"
    assert classify_failure("+    x = 1\n", "AssertionError: 1 != 2") == "behavioral"

    spec = build_bugfix_spec("old", "new", "keep")
    ctx = build_reviewer_context(goal="fix bug", delta_files=["a.py"], diff_text="+@pytest.mark.skip\n", bugfix_spec=spec)
    assert ctx["bugfix_spec"]["expected"] == "new"
    assert ctx["auto_findings"][0]["taxonomy"] == "reward-hacking"


def test_plan_gate_midflight_steer_and_worktree_gate() -> None:
    gate = EditablePlanGate(steps=["s1", "s2"], target_files=["a.py", "b.py"])
    assert gate.can_mutate() is False
    gate.edit(["s1", "s2", "s3"])
    assert gate.revision == 2 and gate.approved is False
    with pytest.raises(ValueError):
        gate.approve(expected_revision=1)
    gate.approve(expected_revision=2)
    assert gate.can_mutate() is True

    sq = MidFlightSteerQueue()
    sq.push("w1", "focus on tests", stop_early=True)
    notes = sq.drain("w1")
    assert len(notes) == 1 and notes[0].stop_early is True
    sq.save_partial("w1", summary="done half", modified_files=["a.py"])
    assert sq.get_partial("w1").modified_files == ("a.py",)

    argv = build_step_commit_argv("/tmp/wt", "step 1", ["a.py"])
    assert argv[0] == ("git", "-C", "/tmp/wt", "add", "--", "a.py")
    assert evaluate_worktree_gate([GateStepResult("lint", ("ruff",), 0)]) == (True, None)
    assert evaluate_worktree_gate([GateStepResult("pytest", ("pytest",), 1)]) == (False, "pytest")


def test_trajectory_edit_memory_plugin_fallback_and_manifest_lock(tmp_path: Path) -> None:
    step = run_stateless_bash("echo hi", cwd=tmp_path, timeout_s=5.0)
    assert step.exit_code == 0 and "hi" in step.stdout_tail
    ti = TrajectoryInspector("r1")
    ti.record_step(kind="bash", exit_code=step.exit_code, duration_ms=step.duration_ms)
    ti.record_step(kind="test", exit_code=1, duration_ms=50, summary="boom")
    assert len(ti.failed_steps()) == 1

    mem_path = tmp_path / "edit-memory.json"
    mem = OwnerEditMemory(mem_path)
    p1 = mem.record(chat_id="c1", before="npm test", after="vitest run", context="desktop")
    assert p1.promoted is False
    assert stat.S_IMODE(mem_path.stat().st_mode) == 0o600
    p2 = mem.record(chat_id="c2", before="npm test", after="vitest run")
    assert p2.promoted is True
    assert len(mem.list_all(promoted_only=True)) == 1
    assert mem.delete(p2.id) is True
    assert mem.list_all() == []

    def _bad() -> None:
        raise RuntimeError("plugin broken")

    rep_standalone = load_plugins_safe({"bad": _bad}, standalone=True)
    assert rep_standalone.standalone is True and rep_standalone.failed == ()
    rep_fallback = load_plugins_safe({"bad": _bad, "good": lambda: "ok"})
    assert rep_fallback.loaded == ("good",) and len(rep_fallback.failed) == 1

    manifest = tmp_path / "manifest.json"
    update_manifest_atomic(manifest, lambda d: {**d, "count": d.get("count", 0) + 1})
    out = update_manifest_atomic(manifest, lambda d: {**d, "count": d.get("count", 0) + 1})
    assert out["count"] == 2
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o600
