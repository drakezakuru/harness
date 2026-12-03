"""Tests for CycleRegistry (`SID-01`): flock, PID/start_time recovery, read_only isolation, owner_nonce."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from harness.cycle import CycleBusy, CycleProtocolError, CycleRegistry, folder_token_for
from harness.limits import Budget


def test_second_claim_raises_cycle_busy_across_permissions(tmp_path: Path) -> None:
    ws = tmp_path / "proj"
    ws.mkdir()
    state = tmp_path / "state"
    r1 = CycleRegistry(ws, state_dir=state, read_only=False)
    r2 = CycleRegistry(ws, state_dir=state, read_only=True)

    token, recovered = r1.claim("c-1", "s-1")
    assert recovered is None
    assert token.status == "running"

    # Even read_only shares active.lock per folder_token -> second start rejected immediately
    with pytest.raises(CycleBusy):
        r2.claim("c-2", "s-2")

    r1.release(token, status="stopped")
    token2, recovered2 = r2.claim("c-2", "s-2")
    assert recovered2 is None
    assert token2.status == "running"
    # In read_only mode, workspace stays untouched (.harness not created in ws)
    assert not (r2.cycle_dir("c-2")).is_relative_to(ws)
    r2.release(token2, status="completed")


def test_live_locked_process_cannot_be_stolen_and_heartbeat_pause_is_not_stale(tmp_path: Path) -> None:
    ws = tmp_path / "proj"
    ws.mkdir()
    state = tmp_path / "state"
    src_dir = Path(__file__).resolve().parents[1] / "src"

    code = (
        "import time, pathlib\n"
        "from harness.cycle import CycleRegistry\n"
        f"reg = CycleRegistry(pathlib.Path({str(ws)!r}), state_dir=pathlib.Path({str(state)!r}))\n"
        "tok, _ = reg.claim('live-c', 'live-s')\n"
        "print('READY', flush=True)\n"
        "time.sleep(5)\n"
        "reg.release(tok, status='stopped')\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={"PYTHONPATH": str(src_dir)},
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "READY"

        # Simulate stale-looking old heartbeat_at (> 1h ago) in token.json: flock still lives -> must NOT steal!
        tok_file = ws / ".harness" / "cycles" / "live-c" / "token.json"
        data = json.loads(tok_file.read_text(encoding="utf-8"))
        data["heartbeat_at"] = "2020-01-01T00:00:00.000Z"
        tok_file.write_text(json.dumps(data), encoding="utf-8")

        inspector = CycleRegistry(ws, state_dir=state)
        assert inspector.recover_stale() is None
        with pytest.raises(CycleBusy):
            inspector.claim("steal", "s-steal")
    finally:
        proc.kill()
        proc.wait(timeout=5)

    # Now process died (SIGKILL): next claim recovers stale token as abandoned and preserves lock file inode.
    nxt = CycleRegistry(ws, state_dir=state)
    lock_inode_before = nxt._lock_path.stat().st_ino
    tok2, recovered = nxt.claim("c-after-kill", "s-after")
    assert recovered is not None and recovered["previous_cycle"] == "live-c"
    old_data = json.loads((ws / ".harness" / "cycles" / "live-c" / "token.json").read_text(encoding="utf-8"))
    assert old_data["status"] == "abandoned"
    nxt.release(tok2, status="completed")
    assert nxt._lock_path.exists() and nxt._lock_path.stat().st_ino == lock_inode_before


def test_release_requires_matching_owner_nonce(tmp_path: Path) -> None:
    ws = tmp_path / "proj"
    ws.mkdir()
    reg = CycleRegistry(ws, state_dir=tmp_path / "state")
    tok, _ = reg.claim("c-1", "s-1")
    forged = type(tok)(**{**tok.to_dict(), "owner_nonce": "wrong-nonce"})
    with pytest.raises(CycleProtocolError):
        reg.release(forged, status="stopped")
    reg.release(tok, status="stopped")


def test_budget_cycles_is_independent_from_cycle_token(tmp_path: Path) -> None:
    b = Budget()
    b.add_cycle()
    reg = CycleRegistry(tmp_path, state_dir=tmp_path / "state")
    tok, _ = reg.claim("c-1", "s-1")
    assert b.cycles == 1 and tok.cycle_id == "c-1"
    assert folder_token_for(tmp_path).startswith("sha256:")
    reg.release(tok, status="completed")
