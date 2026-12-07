"""Tests for pre-step budget fuse (80% warning, 100% hard stop with 0 extra calls) (`LIF-07`)."""

from __future__ import annotations

import io
import json
import time
from pathlib import Path

from conftest import FakeModel, act
from sqwidix.config import parse
from sqwidix.loop import Deps
from sqwidix.model import ModelReply
from sqwidix.sidecar import SidecarServer


def test_budget_warning_at_80_pct_and_hard_stop_at_100_pct(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    cfg = parse({
        "workspace": {"root": str(ws)},
        "session": {"dir": str(tmp_path / "sessions")},
    })

    # Each reply reports 450+450 = 900 tokens; limit is 1000 tokens.
    # Call 1 (0/1000): allowed -> accumulates 900 tokens (90% >= 80%).
    # Call 2 pre-check (900/1000): emits single budget.warning (90%), allowed -> accumulates 1800 (>= 100%).
    # Call 3 pre-check (1800 >= 1000): MUST raise budget_exceeded BEFORE calling model!
    model = FakeModel(
        [
            ModelReply(act("search_files", pattern="*.py"), 450, 450),
            ModelReply(act("search_files", pattern="*.md"), 450, 450),
            ModelReply(act("finish", summary="SHOULD NEVER RUN"), 10, 10),
        ],
    )

    stdin_lines = json.dumps({
        "v": 1, "id": "c1", "cmd": "start", "cycle": "c-bud", "session": "s-bud",
        "resume": False, "workspace": str(ws), "goal": "work",
        "role": "coder", "permission": "full", "deadline": {"kind": "until_stop"},
        "network": "denied", "limits": {"tokens": 1000},
    }) + "\n"
    out = io.StringIO()
    srv = SidecarServer(
        cfg,
        stdin=io.StringIO(stdin_lines),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda _c, _cmd: Deps(model=model, approval_mode="ultra"),
    )
    # Wait for worker before EOF closes: keep open briefly via two-step drive
    buf_in = io.StringIO(stdin_lines)
    srv._emit_ready()
    srv.handle_command(stdin_lines.strip())
    assert srv._worker is not None
    srv._worker.join(timeout=10)

    frames = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
    warnings = [f for f in frames if f.get("event") == "budget.warning"]
    assert len(warnings) == 1 and warnings[0]["limit_kind"] == "tokens"
    finished = [f for f in frames if f.get("event") == "finished"]
    assert len(finished) == 1 and finished[0]["stop_reason"] == "budget_exceeded" and finished[0]["partial"] is True
    assert len(model.calls) == 2
