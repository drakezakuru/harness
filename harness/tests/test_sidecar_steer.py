"""Tests for `steer` over `SidecarServer` (`SID-02` / `C`)."""

from __future__ import annotations

import io
import json
import threading
import time
from pathlib import Path

from conftest import FakeModel, act
from harness.config import parse
from harness.loop import STEER_HEADER, Deps
from harness.sidecar import SidecarServer


def test_sidecar_steer_accepted_and_applied_at_step_boundary(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = parse({"workspace": {"root": str(ws)}, "session": {"dir": str(tmp_path / "sessions")}})
    step1_done = threading.Event()
    release_step1 = threading.Event()

    class PausedFirstStepModel(FakeModel):
        def complete(self, messages):
            if len(self.calls) == 0:
                res = super().complete(messages)
                step1_done.set()
                release_step1.wait(timeout=5.0)
                return res
            return super().complete(messages)

    model = PausedFirstStepModel([act("search_files", pattern="*.py"), act("finish", summary="applied steer")])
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
        "v": 1, "id": "s1", "cmd": "start", "cycle": "cy-st", "session": "ses-st",
        "resume": False, "workspace": str(ws), "goal": "scan",
        "role": "coder", "permission": "full", "deadline": {"kind": "minutes", "minutes": 5},
        "network": "denied",
    }))
    assert step1_done.wait(timeout=5.0)

    srv.handle_command(json.dumps({
        "v": 1, "id": "st-cmd", "cmd": "steer", "request_id": "req-99", "kind": "note", "text": "only *.md",
    }))
    release_step1.set()
    assert srv._worker is not None
    srv._worker.join(timeout=5.0)

    frames = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
    assert any(f.get("event") == "steer.accepted" and f["request_id"] == "req-99" for f in frames)
    assert STEER_HEADER in model.calls[1][-1]["content"] and "only *.md" in model.calls[1][-1]["content"]
