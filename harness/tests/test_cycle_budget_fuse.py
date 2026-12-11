"""Sidecar cycle boundary: A20 rejects a token budget before a worker starts (`LIF-07`)."""

from __future__ import annotations

import io
import json
from pathlib import Path

from conftest import FakeModel, act
from sqwidix.config import parse
from sqwidix.loop import Deps
from sqwidix.sidecar import SidecarServer


def test_sidecar_rejects_token_limits_before_worker(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = parse({
        "workspace": {"root": str(ws)},
        "session": {"dir": str(tmp_path / "sessions")},
    })
    model = FakeModel([act("finish", summary="SHOULD NEVER RUN")])

    start = json.dumps({
        "v": 1, "id": "c1", "cmd": "start", "cycle": "c-bud", "session": "s-bud",
        "resume": False, "workspace": str(ws), "goal": "work",
        "role": "coder", "permission": "full", "deadline": {"kind": "until_stop"},
        "network": "denied", "limits": {"tokens": 1000},
    }) + "\n"
    out = io.StringIO()
    srv = SidecarServer(
        cfg,
        stdin=io.StringIO(start),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda _c, _cmd: Deps(model=model, approval_mode="ultra"),
    )
    srv._emit_ready()
    srv.handle_command(start.strip())

    frames = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
    errors = [f for f in frames if f.get("error") or f.get("event") == "error"]
    assert errors, frames
    assert "A20" in json.dumps(errors, ensure_ascii=False)
    assert srv._worker is None
    assert model.calls == []
