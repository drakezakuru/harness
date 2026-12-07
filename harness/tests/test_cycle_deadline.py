from __future__ import annotations

import io
import json
from pathlib import Path

from sqwidix.config import ArtifactsConfig, Config, ModelConfig, SessionConfig, WorkspaceConfig
from sqwidix.limits import Limits
from sqwidix.loop import Deps
from sqwidix.model import ModelReply
from sqwidix.sidecar import SidecarServer


class _TimedFakeModel:
    def __init__(self, clock_box: list[float], script: list[str]) -> None:
        self._clock = clock_box
        self._script = list(script)
        self.calls = 0

    def check(self) -> bool:
        return True

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        self.calls += 1
        text = self._script.pop(0) if self._script else '{"action": "finish", "params": {"summary": "done", "limitations": ""}}'
        return ModelReply(text=text, input_tokens=20, output_tokens=10)


def _cfg(ws: Path, sdir: Path) -> Config:
    return Config(
        model=ModelConfig(model="fake-local"),
        workspace=WorkspaceConfig(root=str(ws)),
        session=SessionConfig(dir=str(sdir)),
        limits=Limits(steps=20, minutes=1),
        artifacts=ArtifactsConfig(ttl_days=1),
    )


def test_deadline_drain_grace_blocks_edits_and_never_self_extends(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.txt").write_text("hello\n", encoding="utf-8")
    sdir = tmp_path / "sess"
    clock_now = [1000.0]

    out = io.StringIO()
    err = io.StringIO()
    stdin = io.StringIO("")
    cfg = _cfg(ws, sdir)

    server = SidecarServer(
        cfg,
        stdin=stdin,
        stdout=out,
        stderr=err,
        clock=lambda: clock_now[0],
        drain_grace_s=300.0,
        deps_factory=lambda c, cmd: Deps(
            model=_TimedFakeModel(clock_now, []),
            approval_mode="careful",
        ),
    )

    server.handle_command(
        json.dumps(
            {
                "v": 1,
                "id": "cmd-dl",
                "cmd": "start",
                "cycle": "c-dl-1",
                "goal": "Deadline enforcement check",
                "role": "lead",
                "permission": "ask",
                "workspace": str(ws),
                "deadline": {"kind": "minutes", "minutes": 1},
                "limits": {"minutes": 1, "steps": 10},
                "network": "denied",
                "usage_tracked": True,
            }
        )
    )
    if server._worker is not None:
        server._worker.join(timeout=5.0)

    initial_deadline = server._deadline_at
    assert initial_deadline == 1060.0

    # At t=1030 (< deadline): edits allowed
    clock_now[0] = 1030.0
    assert server.deadline_status() == (False, False)
    pre_ok = server._hooks.dispatch("PreToolUse", {"tool_name": "write", "agent_id": "root"})
    assert pre_ok.allow is True

    # At t=1060 (== deadline): drain begins — new edits blocked, read-only still allowed (< 5 min grace)
    clock_now[0] = 1060.0
    assert server.deadline_status() == (True, False)
    pre_edit = server._hooks.dispatch("PreToolUse", {"tool_name": "write", "agent_id": "root"})
    assert pre_edit.allow is False
    assert "deadline" in pre_edit.reason
    pre_read = server._hooks.dispatch("PreToolUse", {"tool_name": "read", "agent_id": "root"})
    assert pre_read.allow is True

    # At t=1360 (+300s drain expired): past drain, never self-extends deadline
    clock_now[0] = 1360.0
    assert server.deadline_status() == (True, True)
    assert server._deadline_at == initial_deadline


def test_deadline_expiry_produces_partial_seconds_exhausted_finished_event(tmp_path: Path) -> None:
    ws = tmp_path / "ws2"
    ws.mkdir()
    sdir = tmp_path / "sess2"
    clock_now = [500.0]

    class _AdvancingModel:
        def check(self) -> bool:
            return True

        def complete(self, messages: list[dict[str, str]]) -> ModelReply:
            # Advance beyond deadline + 300s drain grace before second model step
            clock_now[0] = 900.0
            return ModelReply(text='{"action": "read", "params": {"path": "."}}', input_tokens=10, output_tokens=5)

    out = io.StringIO()
    server = SidecarServer(
        _cfg(ws, sdir),
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        clock=lambda: clock_now[0],
        drain_grace_s=300.0,
        deps_factory=lambda c, cmd: Deps(model=_AdvancingModel(), approval_mode="careful"),
    )
    server.handle_command(
        json.dumps(
            {
                "v": 1,
                "id": "cmd-dl-2",
                "cmd": "start",
                "cycle": "c-dl-2",
                "goal": "Exhaust deadline",
                "role": "lead",
                "permission": "read_only",
                "workspace": str(ws),
                "deadline": {"kind": "minutes", "minutes": 1},
                "network": "denied",
                "usage_tracked": True,
            }
        )
    )
    assert server._worker is not None
    server._worker.join(timeout=5.0)

    frames = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
    finished = [f for f in frames if f.get("event") == "finished"]
    assert len(finished) == 1
    assert finished[0]["partial"] is True
    assert finished[0]["stop_reason"] == "seconds_exhausted"
