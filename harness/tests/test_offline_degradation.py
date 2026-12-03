"""Tests for offline degradation: network:denied tool exclusion & Not tracked semantics (`LIF-08`)."""

from __future__ import annotations

import io
import json
from pathlib import Path

from conftest import FakeModel, act
from harness.config import ModelConfig
from harness.loop import Deps
from harness.sidecar import SidecarServer


def test_sidecar_network_denied_excludes_web_tools_and_enforces_until_stop_fallback(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    from harness.config import parse

    cfg = parse({
        "workspace": {"root": str(ws)},
        "session": {"dir": str(tmp_path / "sessions")},
        "model": {"input_usd_per_mtok": 0.0, "output_usd_per_mtok": 0.0},
    })
    cmds = "\n".join([
        json.dumps({
            "v": 1, "id": "c1", "cmd": "start", "cycle": "c-off", "session": "s-off",
            "resume": False, "workspace": str(ws), "goal": "try web_fetch offline",
            "role": "lead", "permission": "ask", "deadline": {"kind": "until_stop"},
            "network": "denied", "usage_tracked": False,
            "limits": {"steps": 100, "minutes": 60},
        }),
        json.dumps({"v": 1, "id": "c2", "cmd": "shutdown"}),
    ]) + "\n"
    out = io.StringIO()
    err = io.StringIO()

    # Script tries forbidden web_fetch, observes denial, then finishes
    model = FakeModel([act("web_fetch", url="https://example.com"), act("finish", summary="offline ok", partial=True)])

    def deps_fn(_c, _cmd):
        return Deps(model=model, approval_mode="careful")

    srv = SidecarServer(cfg, stdin=io.StringIO(""), stdout=out, stderr=err, deps_factory=deps_fn)
    srv._emit_ready()
    srv.handle_command(json.dumps({
        "v": 1, "id": "c1", "cmd": "start", "cycle": "c-off", "session": "s-off",
        "resume": False, "workspace": str(ws), "goal": "try web_fetch offline",
        "role": "lead", "permission": "ask", "deadline": {"kind": "until_stop"},
        "network": "denied", "usage_tracked": False,
        "limits": {"steps": 100, "minutes": 60},
    }))
    assert srv._worker is not None
    srv._worker.join(timeout=5.0)
    srv.handle_command(json.dumps({"v": 1, "id": "c2", "cmd": "shutdown"}))
    assert "не разрешено" in model.calls[1][-1]["content"]
