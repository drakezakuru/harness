"""Owned process cleanup uses real local children, never remote services."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import replace
from pathlib import Path

import pytest

from dontdo.guards import process_group as guard
from dontdo.guards.base import GuardViolation

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="requires Linux /proc")


_PROGRAM = '''
import json, os, signal, subprocess, sys, time
from pathlib import Path
role, layout = sys.argv[1:]
if role == "leaf":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if layout == "chdir": os.chdir("/tmp")
    while True: time.sleep(1)
if role == "child":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    leaf = subprocess.Popen([sys.executable, __file__, "leaf", layout])
    # Wait for leaf to install its handler before advertising readiness.
    time.sleep(.1)
    Path("ready.json").write_text(json.dumps({"child": os.getpid(), "leaf": leaf.pid, "target": os.getppid() if layout == "timeout" else os.getpid()}))
    while True: time.sleep(1)
command = [sys.executable, __file__, "child", layout]
if layout == "timeout": command = ["timeout", "60", *command]
child = subprocess.Popen(command)
while True: time.sleep(1)
'''


@pytest.fixture
def tree(tmp_path):
    launched = []

    def start(layout="ordinary", dedicated=True):
        if layout == "timeout" and shutil.which("timeout") is None:
            pytest.skip("GNU timeout unavailable")
        script = tmp_path / "child.py"
        script.write_text(_PROGRAM)
        ready = tmp_path / "ready.json"
        launcher = subprocess.Popen(
            [sys.executable, str(script), "launcher", layout], cwd=tmp_path,
            start_new_session=dedicated, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        launched.append((launcher, []))
        deadline = time.monotonic() + 5
        while not ready.exists():
            assert launcher.poll() is None
            if time.monotonic() >= deadline:
                pytest.fail("child readiness timed out")
            time.sleep(.01)
        payload = json.loads(ready.read_text())
        identities = []
        for pid in {launcher.pid, *payload.values()}:
            identity = guard.capture_process(pid)
            assert identity is not None
            identities.append(identity)
        launched[-1] = (launcher, identities)
        return launcher, payload, identities

    yield start
    # Test teardown only signals exact identities recorded by this fixture.
    for launcher, identities in launched:
        for identity in identities:
            current = guard.capture_process(identity.pid)
            if current is not None and current.start_ticks == identity.start_ticks and current.state != "Z":
                try:
                    os.kill(identity.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if launcher.poll() is None:
            launcher.kill()
        launcher.wait(timeout=5)


def _assert_dead(identities):
    for expected in identities:
        current = guard.capture_process(expected.pid)
        assert current is None or current.start_ticks != expected.start_ticks or current.state in {"Z", "X", "x"}


@pytest.mark.parametrize("layout", ["ordinary", "timeout"])
def test_terminate_owned_removes_child_and_grandchild(tree, tmp_path, layout):
    launcher, payload, identities = tree(layout)
    expected = guard.capture_process(launcher.pid)
    result = guard.terminate_owned(
        launcher.pid, expected_start_ticks=expected.start_ticks,
        target_pid=payload["target"], workspace=tmp_path, grace_seconds=.05,
    )
    assert result["confirmed"] is True
    assert result["pending"] == []
    assert set(result["signaled"]) == {item.pid for item in identities}
    _assert_dead(identities)
    launcher.wait(timeout=2)


def test_shared_calling_group_never_uses_killpg(tree, tmp_path, monkeypatch):
    launcher, payload, identities = tree(dedicated=False)
    monkeypatch.setattr(os, "killpg", lambda *args: pytest.fail("shared caller group signaled"))
    result = guard.terminate_tree(launcher.pid, workspace=tmp_path, grace_seconds=.05)
    assert result["confirmed"]
    _assert_dead(identities)


def test_timeout_actual_group_is_signaled_first(tree, tmp_path, monkeypatch):
    launcher, payload, identities = tree("timeout")
    target = guard.capture_process(payload["target"])
    assert target.pgid == target.pid
    calls = []
    real_killpg = os.killpg

    def record(pgid, signum):
        calls.append((pgid, signum))
        real_killpg(pgid, signum)

    monkeypatch.setattr(os, "killpg", record)
    result = guard.terminate_tree(
        launcher.pid, target_pid=target.pid, workspace=tmp_path, grace_seconds=.05,
    )
    assert result["confirmed"]
    assert calls[0] == (target.pgid, signal.SIGTERM)
    assert (launcher.pid, signal.SIGTERM) in calls
    _assert_dead(identities)


def test_wrong_start_ticks_does_not_signal(tree, tmp_path, monkeypatch):
    launcher, _, identities = tree()
    expected = guard.capture_process(launcher.pid)
    monkeypatch.setattr(os, "killpg", lambda *args: pytest.fail("wrong identity signaled"))
    monkeypatch.setattr(guard, "_signal_process", lambda *args: pytest.fail("wrong identity signaled"))
    with pytest.raises(GuardViolation) as exc:
        guard.terminate_tree(launcher.pid, expected_start_ticks=expected.start_ticks + 1, workspace=tmp_path)
    assert exc.value.rule == "B10"
    assert launcher.poll() is None
    assert all(guard.capture_process(item.pid).state != "Z" for item in identities)


def test_target_outside_launcher_tree_does_not_signal(tree, tmp_path, monkeypatch):
    launcher, _, _ = tree()
    monkeypatch.setattr(os, "killpg", lambda *args: pytest.fail("foreign target signaled"))
    with pytest.raises(GuardViolation) as exc:
        guard.terminate_tree(launcher.pid, target_pid=os.getpid(), workspace=tmp_path)
    assert exc.value.rule == "B10"
    assert launcher.poll() is None


def test_wrong_workspace_does_not_signal(tree, tmp_path):
    launcher, _, _ = tree()
    other = tmp_path / "other"
    other.mkdir()
    with pytest.raises(GuardViolation):
        guard.terminate_tree(launcher.pid, workspace=other)
    assert launcher.poll() is None


def test_missing_target_receipt_still_cleans_launcher_tree(tree, tmp_path):
    launcher, _, identities = tree()
    result = guard.terminate_tree(launcher.pid, target_pid=999999999, workspace=tmp_path, grace_seconds=.05)
    assert result["confirmed"]
    _assert_dead(identities)


def test_capture_process_handles_parens_and_newlines(monkeypatch):
    fields = ["S", "17", "23", "29", *(["0"] * 15), "31415"]
    monkeypatch.setattr(Path, "read_text", lambda self: "42 (odd) cmd(\n) name) " + " ".join(fields))
    assert guard._stat(42) == (31415, 23, 29, 17, "S")


def test_capture_process_current_identity():
    current = guard.capture_process(os.getpid())
    assert current.pid == os.getpid()
    assert current.ppid == os.getppid()
    assert current.pgid == os.getpgrp()
    assert current.session == os.getsid(0)
    assert current.uid == os.geteuid()
    assert current.start_ticks > 0
    assert current.cwd == Path.cwd()


@pytest.mark.parametrize("pid", [0, -1, True, "42"])
def test_invalid_pid_denied(pid):
    with pytest.raises(GuardViolation):
        guard.capture_process(pid)


def test_cannot_terminate_self():
    with pytest.raises(GuardViolation):
        guard.terminate_tree(os.getpid())


def test_missing_launcher_and_no_target_is_unconfirmed():
    assert guard.terminate_tree(999999999) == {"confirmed": False, "signaled": [], "pending": [999999999]}


def test_missing_launcher_cannot_authorize_live_target():
    with pytest.raises(GuardViolation):
        guard.terminate_tree(999999999, target_pid=os.getpid())


def test_wrong_uid_denied(tree, tmp_path, monkeypatch):
    launcher, _, _ = tree()
    actual = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: actual + 1)
    with pytest.raises(GuardViolation):
        guard.terminate_tree(launcher.pid, workspace=tmp_path)
    assert launcher.poll() is None


def test_group_capture_and_changed_leader_denied(tree, tmp_path, monkeypatch):
    launcher, _, _ = tree()
    group = guard.capture_owned_group(launcher.pid, workspace=tmp_path)
    assert group.pgid == launcher.pid
    wrong = replace(group, leader=replace(group.leader, start_ticks=group.leader.start_ticks + 1))
    monkeypatch.setattr(os, "killpg", lambda *args: pytest.fail("changed leader signaled"))
    with pytest.raises(GuardViolation):
        guard.signal_owned_group(wrong, signal.SIGTERM)
    assert launcher.poll() is None


def test_group_new_foreign_member_denied(tree, tmp_path, monkeypatch):
    launcher, _, _ = tree()
    group = guard.capture_owned_group(launcher.pid, workspace=tmp_path)
    snapshot = guard._snapshot()
    foreign = replace(group.leader, pid=999999998, ppid=1)
    snapshot[foreign.pid] = foreign
    monkeypatch.setattr(guard, "_snapshot", lambda: snapshot)
    monkeypatch.setattr(os, "killpg", lambda *args: pytest.fail("foreign group signaled"))
    with pytest.raises(GuardViolation) as exc:
        guard.signal_owned_group(group, signal.SIGTERM)
    assert exc.value.rule == "B10"
    assert launcher.poll() is None


def test_group_dead_leader_signals_only_recorded_children(tree, tmp_path, monkeypatch):
    launcher, _, identities = tree()
    group = guard.capture_owned_group(launcher.pid, workspace=tmp_path)
    launcher.terminate()
    launcher.wait(timeout=2)
    monkeypatch.setattr(os, "killpg", lambda *args: pytest.fail("missing leader cannot authorize killpg"))
    assert guard.signal_owned_group(group, signal.SIGKILL)
    deadline = time.monotonic() + 2
    while guard._remaining({item.pid: item for item in identities}) and time.monotonic() < deadline:
        time.sleep(.01)
    _assert_dead(identities)


def test_no_reaping_other_children(tree, tmp_path):
    launcher, _, _ = tree()
    child = subprocess.Popen([sys.executable, "-c", "raise SystemExit(23)"])
    try:
        time.sleep(.05)
        result = guard.terminate_tree(launcher.pid, workspace=tmp_path, grace_seconds=.05)
        assert result["confirmed"]
        # waitpid would fail with ChildProcessError if cleanup reaped this child.
        pid, status = os.waitpid(child.pid, 0)
        child.returncode = os.waitstatus_to_exitcode(status)
        assert pid == child.pid
        assert child.returncode == 23
    finally:
        child.wait(timeout=2)


@pytest.mark.parametrize("layout", ["ordinary", "timeout"])
def test_retained_session_cleans_orphans_after_leader_reaped(tree, tmp_path, layout):
    launcher, _, identities = tree(layout)
    token = guard.capture_owned_session(launcher.pid, workspace=tmp_path)
    assert token is not None
    try:
        launcher.terminate()
        launcher.wait(timeout=2)
        assert guard.capture_process(launcher.pid) is None
        result = guard.terminate_owned(
            launcher.pid, expected_start_ticks=token.leader.start_ticks,
            workspace=tmp_path, grace_seconds=.05, session=token,
        )
        assert result["confirmed"]
        assert result["pending"] == []
        _assert_dead(identities)
    finally:
        token.close()
        token.close()


def test_retained_session_child_may_chdir_outside_workspace(tree, tmp_path):
    launcher, payload, identities = tree("chdir")
    token = guard.capture_owned_session(launcher.pid, workspace=tmp_path)
    assert token is not None
    assert guard.capture_process(payload["leaf"]).cwd == Path("/tmp")
    try:
        launcher.terminate()
        launcher.wait(timeout=2)
        result = guard.terminate_owned(launcher.pid, workspace=tmp_path, session=token, grace_seconds=.05)
        assert result["confirmed"]
        _assert_dead(identities)
    finally:
        token.close()


def test_closed_session_token_cannot_authorize_cleanup(tree, tmp_path):
    launcher, _, _ = tree()
    token = guard.capture_owned_session(launcher.pid, workspace=tmp_path)
    token.close()
    with pytest.raises(GuardViolation):
        guard.terminate_owned(launcher.pid, session=token)
    assert launcher.poll() is None


def test_group_membership_drift_cleanup_still_signals_pinned_tree(tree, tmp_path, monkeypatch):
    launcher, _, identities = tree()
    def drift(*args):
        raise guard._MembershipChanged()
    monkeypatch.setattr(guard, "signal_owned_group", drift)
    result = guard.terminate_owned(launcher.pid, workspace=tmp_path, grace_seconds=.05)
    assert result["confirmed"]
    _assert_dead(identities)


@pytest.mark.parametrize("grace", [-1, float("nan"), float("inf")])
def test_invalid_grace_fails_before_signaling(grace):
    with pytest.raises(GuardViolation) as exc:
        guard.terminate_tree(999999999, grace_seconds=grace)
    assert exc.value.rule == "B16"
