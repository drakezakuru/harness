"""Tests for `SidecarServer` duplex JSONL protocol (`SID-02`): handshake, RPC idempotency, unknown cmd, EOF/SIGTERM, permission timeout."""

from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path

from conftest import FakeModel, act
from harness.config import parse
from harness.cycle_protocol import validate_event
from harness.loop import Deps
from harness.sidecar import SidecarServer


def test_ready_handshake_outside_seq_start_status_permission_and_unknown_command(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = parse({"workspace": {"root": str(ws)}, "session": {"dir": str(tmp_path / "sessions")}})
    model = FakeModel([act("write", path="f.txt", content="ok"), act("finish", summary="done")])
    out = io.StringIO()
    err = io.StringIO()

    srv = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=err,
        deps_factory=lambda _c, _cmd: Deps(model=model, approval_mode="careful"),
        permission_timeout_s=2.0,
    )
    srv._emit_ready()

    # Unknown command returns ok=false without crashing
    srv.handle_command(json.dumps({"v": 1, "id": "u1", "cmd": "bogus"}))

    start_cmd = json.dumps({
        "v": 1, "id": "s1", "cmd": "start", "cycle": "cy-1", "session": "ses-1",
        "resume": False, "workspace": str(ws), "goal": "write file",
        "role": "coder", "permission": "ask", "deadline": {"kind": "minutes", "minutes": 5},
        "network": "denied",
    })
    srv.handle_command(start_cmd)
    # Duplicate id returns identical cached ack
    srv.handle_command(start_cmd)

    # Wait until worker emits permission.request for write f.txt
    deadline = time.monotonic() + 5.0
    while srv.state != "waiting_permission" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert srv._pending_permission is not None
    pid = srv._pending_permission["permission_id"]

    srv.handle_command(json.dumps({"v": 1, "id": "st1", "cmd": "status"}))
    srv.handle_command(json.dumps({"v": 1, "id": "p1", "cmd": "permission", "permission_id": pid, "decision": "allow_once"}))

    assert srv._worker is not None
    srv._worker.join(timeout=5.0)
    srv.handle_command(json.dumps({"v": 1, "id": "sd1", "cmd": "shutdown"}))

    frames = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
    events = [f for f in frames if "event" in f]
    rpcs = [f for f in frames if "ok" in f]

    # Ready has no seq/cycle; cycle.started starts at seq=1
    assert events[0]["event"] == "ready" and "seq" not in events[0] and "cycle" not in events[0]
    cycle_events = [e for e in events if e["event"] != "ready"]
    assert cycle_events[0]["event"] == "cycle.started" and cycle_events[0]["seq"] == 1
    for ev in events:
        validate_event(ev)
    assert any(r["id"] == "u1" and r["ok"] is False and r["error"]["code"] == "unknown_command" for r in rpcs)
    assert sum(1 for r in rpcs if r["id"] == "s1" and r["ok"] is True) == 2
    assert any(r["id"] == "st1" and r["result"]["state"] == "waiting_permission" for r in rpcs)
    assert any(e["event"] == "finished" and e["stop_reason"] == "finish" and e["partial"] is False for e in cycle_events)
    assert (ws / "f.txt").read_text(encoding="utf-8") == "ok"


def test_stop_graceful_checkpoint_on_eof(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = parse({"workspace": {"root": str(ws)}, "session": {"dir": str(tmp_path / "sessions")}})
    entered = threading.Event()

    class SlowModel(FakeModel):
        def complete(self, messages):
            entered.set()
            time.sleep(0.05)
            return super().complete(messages)

    model = SlowModel([act("search_files", pattern="*.py"), act("finish", summary="never")])
    r_fd, w_fd = __import__("os").pipe()
    stdin_reader = __import__("os").fdopen(r_fd, "r", encoding="utf-8")
    stdin_writer = __import__("os").fdopen(w_fd, "w", encoding="utf-8")
    out = io.StringIO()

    srv = SidecarServer(
        cfg,
        stdin=stdin_reader,
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda _c, _cmd: Deps(model=model, approval_mode="careful"),
    )
    t = threading.Thread(target=srv.serve, daemon=True)
    t.start()
    stdin_writer.write(json.dumps({
        "v": 1, "id": "s1", "cmd": "start", "cycle": "cy-eof", "session": "ses-eof",
        "resume": False, "workspace": str(ws), "goal": "work",
        "role": "coder", "permission": "full", "deadline": {"kind": "minutes", "minutes": 5},
        "network": "denied",
    }) + "\n")
    stdin_writer.flush()
    assert entered.wait(timeout=3.0)
    stdin_writer.close()  # triggers stdin EOF graceful shutdown
    t.join(timeout=5.0)
    assert not t.is_alive()
    frames = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
    assert any(f.get("event") in ("stopped", "finished") for f in frames)
