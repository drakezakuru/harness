"""Tests for Plan-before-Edit (`waiting_plan`, READ_ONLY_TOOLS enforcement, `plan.approve`) (`SID-02`)."""

from __future__ import annotations

import io
import json
import time
from pathlib import Path

from conftest import FakeModel, act
from harness.config import parse
from harness.loop import Deps
from harness.sidecar import SidecarServer


def test_plan_before_edit_holds_readonly_until_plan_approve(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = parse({
        "workspace": {"root": str(ws)},
        "session": {"dir": str(tmp_path / "sessions")},
    })

    # Phase 1 (pre-plan): tries write -> rejected; finishes plan -> enters waiting_plan.
    # Phase 2 (after plan.approve): writes target.txt -> finishes!
    phase = [0]

    def script(messages):
        if phase[0] == 0:
            n = sum(1 for m in messages if m["role"] == "assistant")
            if n == 0:
                return act("write", path="early.txt", content="must fail")
            assert "не разрешено" in messages[-1]["content"]
            phase[0] = 1
            return act("finish", summary="Plan: create target.txt")
        n = sum(1 for m in messages if m["role"] == "assistant")
        if n == 0:
            return act("write", path="target.txt", content="approved-edit")
        return act("finish", summary="Executed plan")

    model = FakeModel(script)
    out = io.StringIO()
    srv = SidecarServer(
        cfg,
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda _c, _cmd: Deps(model=model, approval_mode="ultra"),
    )
    srv._emit_ready()
    srv.handle_command(json.dumps({
        "v": 1, "id": "s1", "cmd": "start", "cycle": "c-plan", "session": "s-plan",
        "resume": False, "workspace": str(ws), "goal": "Add target file",
        "role": "coder", "permission": "full", "deadline": {"kind": "minutes", "minutes": 10},
        "network": "denied", "plan_before_edit": True,
    }))

    deadline = time.monotonic() + 5.0
    while srv.state != "waiting_plan" and time.monotonic() < deadline:
        time.sleep(0.01)
    assert srv.state == "waiting_plan" and srv.waiting_on == "plan"
    assert not (ws / "early.txt").exists() and not (ws / "target.txt").exists()

    plan = next(frame for frame in map(json.loads, out.getvalue().splitlines()) if frame.get("event") == "plan.ready")
    srv.handle_command(json.dumps({"v": 1, "id": "p1", "cmd": "plan.approve", "plan_id": plan["plan_id"], "decision": "approve"}))
    assert srv._worker is not None
    srv._worker.join(timeout=5.0)
    assert srv.state == "completed"
    assert (ws / "target.txt").read_text(encoding="utf-8") == "approved-edit"
