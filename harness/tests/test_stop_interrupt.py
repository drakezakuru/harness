from __future__ import annotations

import io
import json
from pathlib import Path

from harness.config import ArtifactsConfig, Config, ModelConfig, SessionConfig, WorkspaceConfig
from harness.limits import Limits
from harness.loop import Deps, run_task
from harness.model import ModelReply
from harness.sidecar import SidecarServer
from harness.stop import CancelToken


def test_cancel_token_graceful_vs_interrupt_and_deferred() -> None:
    tok = CancelToken()
    tok.request("graceful", reason="user")
    assert tok.is_set is True and tok.is_interrupt is False
    tok.request("interrupt", reason="interrupt")
    assert tok.is_interrupt is True and tok.mode == "interrupt"
    tok.mark_deferred("uninterruptible_boundary")
    assert tok.is_deferred is True and tok.deferred_reason == "uninterruptible_boundary"
    tok.clear_deferred()
    assert tok.is_deferred is False


def test_interrupt_stops_loop_with_aborted_and_effect_fields(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    sdir = tmp_path / "sess"
    cfg = Config(
        model=ModelConfig(model="fake-local"),
        workspace=WorkspaceConfig(root=str(ws)),
        session=SessionConfig(dir=str(sdir)),
        limits=Limits(steps=10),
        artifacts=ArtifactsConfig(ttl_days=1),
    )
    cancel = CancelToken()

    class _CancelModel:
        def check(self) -> bool:
            return True

        def complete(self, messages: list[dict[str, str]]) -> ModelReply:
            cancel.request("interrupt", reason="interrupt")
            cancel.set_effect("none")
            return ModelReply(text='{"action": "read", "params": {"path": "."}}', input_tokens=5, output_tokens=5)

    rep = run_task(cfg, Deps(model=_CancelModel(), approval_mode="careful", cancel=cancel), "interrupt test", "s-int")
    assert rep.stop_reason == "stopped"
    assert rep.partial is True
    assert rep.aborted is True
    assert rep.abort_effect == "none"


def test_sidecar_stop_deferred_when_in_uninterruptible_boundary(tmp_path: Path) -> None:
    ws = tmp_path / "ws_def"
    ws.mkdir()
    sdir = tmp_path / "sess_def"
    cfg = Config(
        model=ModelConfig(model="fake-local"),
        workspace=WorkspaceConfig(root=str(ws)),
        session=SessionConfig(dir=str(sdir)),
        limits=Limits(steps=10),
        artifacts=ArtifactsConfig(ttl_days=1),
    )
    out = io.StringIO()
    srv = SidecarServer(cfg, stdin=io.StringIO(""), stdout=out, stderr=io.StringIO())
    srv.cancel = CancelToken()
    srv.cycle_id = "c-def"
    srv.session_id = "s-def"
    srv.state = "running"
    from harness.cycle import EventLedger

    srv.ledger = EventLedger(sdir / "def_cycle")
    srv._in_uninterruptible = True
    srv.handle_command(json.dumps({"v": 1, "id": "cmd-int", "cmd": "stop", "mode": "interrupt", "reason": "interrupt"}))

    frames = [json.loads(ln) for ln in out.getvalue().splitlines() if ln.strip()]
    deferred = [f for f in frames if f.get("event") == "stop.deferred"]
    assert len(deferred) == 1
    assert deferred[0]["mode"] == "interrupt"
    assert deferred[0]["tool"] == "step"
    assert deferred[0]["effect"] == "unknown"
    assert srv.cancel.is_deferred is True
