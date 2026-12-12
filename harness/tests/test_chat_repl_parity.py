from __future__ import annotations

import time
from pathlib import Path

from sqwidix.config import Config, CycleConfig, SessionConfig, WorkspaceConfig
from sqwidix.loop import Deps
from sqwidix.patch import TurnCheckpointStore
from sqwidix.tui import LocalOfflineSwarmdeckClient
from sqwidix.tui.chat_repl import ChatReplState, WorkerProgressIndicator, _handle_slash


def _make_state(tmp_path: Path) -> ChatReplState:
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    sess = tmp_path / "sessions"
    sess.mkdir(parents=True, exist_ok=True)
    cfg = Config(workspace=WorkspaceConfig(root=str(ws)), session=SessionConfig(dir=str(sess)),
                 cycle=CycleConfig(profile="advanced"))
    return ChatReplState(cfg=cfg, deps=Deps(model=None), client=LocalOfflineSwarmdeckClient(cfg))  # type: ignore[arg-type]


def test_chat_repl_slash_commands_parity(tmp_path: Path) -> None:
    state = _make_state(tmp_path)
    out: list[str] = []

    # /model
    _handle_slash(state, "/model gpt-5-mini", out.append)
    assert state.model_override == "gpt-5-mini"
    assert "gpt-5-mini" in out[-1]

    # /mode
    _handle_slash(state, "/mode ultra", out.append)
    assert state.approval_mode == "ultra"

    # /dict
    _handle_slash(state, "/dict JEV=Joint Verification Gate", out.append)
    assert state.dictionary["JEV"] == "Joint Verification Gate"
    _handle_slash(state, "/dict JEV", out.append)
    assert "Joint Verification Gate" in out[-1]

    # /branch
    state.history.append("msg-1")
    _handle_slash(state, "/branch exp", out.append)
    assert state.active_branch == "exp"
    state.history.append("msg-2")
    _handle_slash(state, "/branch switch main", out.append)
    assert state.active_branch == "main"
    assert state.history == ["msg-1"]

    # /undo
    f = Path(state.cfg.workspace.root) / "demo.txt"
    f.write_text("v1", encoding="utf-8")
    cp = TurnCheckpointStore(state.cfg.session.dir, state.cfg.workspace.root)
    cp.save(1, ["demo.txt"])
    f.write_text("v2", encoding="utf-8")
    _handle_slash(state, "/undo", out.append)
    assert f.read_text(encoding="utf-8") == "v1"
    assert "откат выполнен" in out[-1]

    # /status
    _handle_slash(state, "/status", out.append)
    assert "ветка: main" in out[-1]
    assert "модель: gpt-5-mini" in out[-1]


def test_worker_progress_indicator_non_blocking() -> None:
    updates: list[str] = []
    ind = WorkerProgressIndicator(updates.append, interval_s=0.02)
    ind.start("тестирование")
    time.sleep(0.07)
    ind.update(3, "сборка")
    time.sleep(0.07)
    ind.stop()
    assert updates
    assert any("шаг 3: сборка" in u for u in updates)
    # Deduplicated: at most 2 emissions (initial state + updated state), no per-tick spam
    assert len(updates) <= 2


def test_worker_progress_indicator_unified_phases() -> None:
    from sqwidix.observability import ProgressPhase

    updates: list[str] = []
    ind = WorkerProgressIndicator(updates.append, interval_s=0.02)
    ind.start("сборка", phase=ProgressPhase.CHILD_RUNNING)
    time.sleep(0.06)
    ind.update(
        2,
        "готово",
        phase=ProgressPhase.COMPLETED,
        session_id="s-1",
        report_path="/tmp/report.md",
    )
    time.sleep(0.06)
    ind.update(2, "остановлено", phase=ProgressPhase.CANCELLED, reason="user_cancel")
    time.sleep(0.06)
    ind.stop()

    assert any("[дочерний агент]" in u and "сборка" in u for u in updates)
    assert any("[завершено]" in u and "отчёт: /tmp/report.md" in u for u in updates)
    assert any("[отменено]" in u and "причина: user_cancel" in u for u in updates)
