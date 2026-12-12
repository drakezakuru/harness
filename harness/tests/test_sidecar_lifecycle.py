from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path

from sqwidix.config import ArtifactsConfig, Config, CycleConfig, ModelConfig, SessionConfig, WorkspaceConfig
from sqwidix.cycle import CycleRegistry, reconcile_cycle_state
from sqwidix.limits import Limits
from sqwidix.loop import Deps
from sqwidix.model import ModelReply
from sqwidix.sidecar import SidecarServer


class _FinishModel:
    def check(self) -> bool:
        return True

    def complete(self, messages: list[dict[str, str]]) -> ModelReply:
        return ModelReply(
            text='{"action": "finish", "params": {"summary": "done cleanly", "limitations": ""}}',
            input_tokens=12,
            output_tokens=8,
        )


def _cfg(ws: Path, sdir: Path, *, profile: str = "simple") -> Config:
    return Config(
        cycle=CycleConfig(profile=profile),
        model=ModelConfig(model="fake-local"),
        workspace=WorkspaceConfig(root=str(ws)),
        session=SessionConfig(dir=str(sdir)),
        limits=Limits(steps=10, minutes=5),
        artifacts=ArtifactsConfig(ttl_days=1),
    )


def test_graceful_shutdown_records_clean_close_and_reconciles_as_paused(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "app.py").write_text("v = 1\n", encoding="utf-8")
    sdir = tmp_path / "sess"
    out = io.StringIO()

    server = SidecarServer(
        _cfg(ws, sdir),
        stdin=io.StringIO(""),
        stdout=out,
        stderr=io.StringIO(),
        deps_factory=lambda c, cmd: Deps(model=_FinishModel(), approval_mode="careful"),
    )
    server.handle_command(
        json.dumps(
            {
                "v": 1,
                "id": "cmd-life-1",
                "cmd": "start",
                "cycle": "c-clean",
                "session": "sess-clean",
                "goal": "Clean finish checkpoint",
                "role": "lead",
                "permission": "ask",
                "workspace": str(ws),
                "deadline": {"kind": "minutes", "minutes": 5},
                "network": "denied",
                "usage_tracked": True,
            }
        )
    )
    assert server._worker is not None
    server._worker.join(timeout=5.0)
    server.handle_command(json.dumps({"v": 1, "id": "cmd-shut", "cmd": "shutdown"}))

    cp = json.loads((sdir / "sess-clean" / "checkpoint.json").read_text(encoding="utf-8"))
    assert cp["clean_close"] is True

    rec = reconcile_cycle_state(ws, state_dir=sdir, session_dir=sdir / "sess-clean")
    assert rec["recovery_kind"] == "paused"
    assert rec["clean_close"] is True
    assert rec["warning"] is None


def test_simulated_crash_vs_paused_and_diff_after_checkpoint_warning(tmp_path: Path) -> None:
    ws = tmp_path / "ws_crash"
    ws.mkdir()
    target = ws / "main.py"
    target.write_text("x = 1\n", encoding="utf-8")
    before_sha = hashlib.sha256(target.read_bytes()).hexdigest()
    sdir = tmp_path / "sess_crash"

    # Simulate an active non-terminal cycle from a dead PID and no clean_close in checkpoint
    reg = CycleRegistry(ws, state_dir=sdir)
    token, _ = reg.claim("c-dead", "sess-dead")
    cp_dir = sdir / "sess-dead"
    cp_dir.mkdir(parents=True, exist_ok=True)
    (cp_dir / "checkpoint.json").write_text(
        json.dumps({"version": 3, "step": 4, "finished": False, "clean_close": False}),
        encoding="utf-8",
    )
    # Forge dead PID & drop flock as OS would after kill -9
    dead_tok = {**token.to_dict(), "pid": 99999999, "start_time": ""}
    tfile = Path(token.project_root) / ".harness" / "cycles" / token.cycle_id / "token.json"
    tfile.write_text(json.dumps(dead_tok), encoding="utf-8")
    import fcntl
    import os

    if reg._fd is not None:
        fcntl.flock(reg._fd, fcntl.LOCK_UN)
        os.close(reg._fd)
        reg._fd = None

    # Mutate file after crash checkpoint
    target.write_text("x = 2\n", encoding="utf-8")

    rec = reconcile_cycle_state(
        ws,
        state_dir=sdir,
        session_dir=cp_dir,
        expected_hashes={"main.py": before_sha},
    )
    assert rec["recovery_kind"] == "recovered_after_crash"
    assert rec["clean_close"] is False
    assert rec["modified_since_checkpoint"] == ["main.py"]
    assert "recovered after unexpected termination" in str(rec["warning"])
    assert "main.py" in str(rec["warning"])


def test_reconcile_never_steals_live_cycle_lock_and_rejects_second_start(tmp_path: Path) -> None:
    ws = tmp_path / "ws_live"
    ws.mkdir()
    sdir = tmp_path / "sess_live"

    reg = CycleRegistry(ws, state_dir=sdir)
    tok, _ = reg.claim("c-live", "sess-live")
    try:
        rec = reconcile_cycle_state(ws, state_dir=sdir)
        assert rec["recovery_kind"] == "live"
        assert rec["status"] == "running"

        out = io.StringIO()
        s2 = SidecarServer(_cfg(ws, sdir, profile="advanced"), stdin=io.StringIO(""), stdout=out, stderr=io.StringIO())
        s2.handle_command(
            json.dumps(
                {
                    "v": 1,
                    "id": "cmd-dup",
                    "cmd": "start",
                    "cycle": "c-second",
                    "goal": "Concurrent forbidden",
                    "role": "lead",
                    "permission": "ask",
                    "workspace": str(ws),
                    "deadline": {"kind": "minutes", "minutes": 5},
                    "network": "denied",
                    "usage_tracked": True,
                }
            )
        )
        resp = json.loads(out.getvalue().strip().splitlines()[0])
        assert resp["ok"] is False
        assert resp["error"]["code"] == "cycle_busy"
    finally:
        reg.release(tok, status="stopped")
