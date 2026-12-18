"""0.1.4.6 I1: the Desktop composer approval mode reaches the engine through the sidecar `start` (`engine_approval`).

`permission` stays the coarse sidecar gate (`ask` for careful/smart/always); `engine_approval` is the exact `--approval`
mode: smart writes routine files in the workspace without a question, always asks before every write. Mock model only.
"""

from __future__ import annotations

import io
import json
import time
from pathlib import Path

import pytest
from conftest import FakeModel, act
from sqwidix.config import parse
from sqwidix.cycle_protocol import ProtocolValidationError, validate_event
from sqwidix.loop import Deps
from sqwidix.sidecar import SidecarServer, resolve_engine_approval


def _run(tmp_path: Path, engine_approval: str | None, *, permission: str = "ask") -> tuple[list[dict], int, Path]:
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = parse({"workspace": {"root": str(ws)}, "session": {"dir": str(tmp_path / "sessions")}})
    model = FakeModel([act("write", path="a.txt", content="one"), act("write", path="b.txt", content="two"),
                       act("finish", summary="done")])
    out = io.StringIO()
    srv = SidecarServer(cfg, stdin=io.StringIO(""), stdout=out, stderr=io.StringIO(),
                        deps_factory=lambda _c, _cmd: Deps(model=model, approval_mode="careful"),
                        permission_timeout_s=5.0)
    srv._emit_ready()
    start = {"v": 1, "id": "s1", "cmd": "start", "cycle": "cy-1", "session": "ses-1", "resume": False,
             "workspace": str(ws), "goal": "write two files", "role": "coder", "permission": permission,
             "deadline": {"kind": "minutes", "minutes": 5}, "network": "denied"}
    if engine_approval is not None:
        start["engine_approval"] = engine_approval
    srv.handle_command(json.dumps(start))
    asked = 0
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        pending = srv._pending_permission
        if pending is not None:
            asked += 1
            srv.handle_command(json.dumps({"v": 1, "id": f"p{asked}", "cmd": "permission",
                                           "permission_id": pending["permission_id"], "decision": "allow_once"}))
            while srv._pending_permission is pending:
                time.sleep(0.005)
            continue
        if srv._worker is not None and not srv._worker.is_alive():
            break
        time.sleep(0.01)
    assert srv._worker is not None
    srv._worker.join(timeout=5.0)
    srv.handle_command(json.dumps({"v": 1, "id": "sd", "cmd": "shutdown"}))
    frames = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
    return frames, asked, ws


def test_smart_writes_routine_workspace_files_without_question(tmp_path):
    frames, asked, ws = _run(tmp_path, "smart")
    assert asked == 0
    assert not any(f.get("event") == "permission.request" for f in frames)
    started = next(f for f in frames if f.get("event") == "cycle.started")
    assert '"engine_approval": "smart"' in json.dumps(started)
    assert (ws / "a.txt").read_text(encoding="utf-8") == "one" and (ws / "b.txt").read_text(encoding="utf-8") == "two"
    for frame in frames:
        if "event" in frame:
            validate_event(frame)


def test_always_asks_before_every_write(tmp_path):
    frames, asked, ws = _run(tmp_path, "always")
    assert asked == 2
    assert sum(1 for f in frames if f.get("event") == "permission.request") == 2
    assert (ws / "b.txt").read_text(encoding="utf-8") == "two"


def test_without_engine_approval_permission_ask_stays_careful(tmp_path):
    # Back-compat: an old start command (no engine_approval) keeps the careful derivation.
    frames, asked, _ws = _run(tmp_path, None)
    started = next(f for f in frames if f.get("event") == "cycle.started")
    assert json.dumps(started).count('"careful"') == 1
    assert asked >= 1


@pytest.mark.parametrize(("permission", "requested", "expected"), [
    ("ask", None, "careful"), ("full", None, "ultra"), ("read_only", None, "careful"),
    ("ask", "careful", "careful"), ("ask", "smart", "smart"), ("ask", "always", "always"), ("full", "ultra", "ultra"),
])
def test_resolve_engine_approval_compatible(permission, requested, expected):
    assert resolve_engine_approval(permission, requested) == expected


@pytest.mark.parametrize(("permission", "requested"), [
    ("ask", "never"), ("ask", "ultra"), ("full", "smart"), ("full", "always"), ("read_only", "smart"),
    ("read_only", "always"), ("ask", "Smart"), ("ask", 1), ("never", None),
])
def test_resolve_engine_approval_refuses_conflicts(permission, requested):
    with pytest.raises(ProtocolValidationError):
        resolve_engine_approval(permission, requested)


def test_conflicting_engine_approval_is_rejected_at_start(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = parse({"workspace": {"root": str(ws)}, "session": {"dir": str(tmp_path / "sessions")}})
    out = io.StringIO()
    srv = SidecarServer(cfg, stdin=io.StringIO(""), stdout=out, stderr=io.StringIO(),
                        deps_factory=lambda _c, _cmd: Deps(model=FakeModel([act("finish", summary="x")]), approval_mode="careful"))
    srv.handle_command(json.dumps({
        "v": 1, "id": "s1", "cmd": "start", "cycle": "cy-1", "session": "ses-1", "resume": False, "workspace": str(ws),
        "goal": "g", "role": "coder", "permission": "full", "engine_approval": "always",
        "deadline": {"kind": "minutes", "minutes": 5}, "network": "denied"}))
    reply = next(json.loads(x) for x in out.getvalue().splitlines() if '"ok"' in x)
    assert reply["ok"] is False and reply["error"]["code"] == "invalid_request"
    assert srv._worker is None
