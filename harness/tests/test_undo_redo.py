"""S133-13: per-step simple-profile snapshots and /undo//redo semantics."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from sqwidix.config import Config, ModelConfig, SessionConfig, WorkspaceConfig
from sqwidix.simple_cycle import (
    RedoConflict,
    RedoUnavailable,
    SimpleCycleHistory,
    UndoConflict,
    UndoUnavailable,
)
from sqwidix.limits import Limits
from sqwidix.loop import Deps
from sqwidix.model import ModelReply
from sqwidix.tui.chat_repl import ChatReplState, _begin_cycle_turn, run_chat_repl


def _workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def test_zero_steps_undo_is_unavailable(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    history = SimpleCycleHistory(tmp_path / "state" / "snapshots", ws)
    assert history.entries == ()
    with pytest.raises(UndoUnavailable) as exc:
        history.undo()
    assert exc.value.code == "undo_unavailable"
    assert "undo_unavailable" in str(exc.value)
    with pytest.raises(RedoUnavailable):
        history.redo()


def test_one_step_undo_redo_roundtrip_restores_modified_added_and_deleted(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    (ws / "a.txt").write_text("base\n", encoding="utf-8")
    (ws / "b.txt").write_text("delete me\n", encoding="utf-8")
    history = SimpleCycleHistory(tmp_path / "state" / "snapshots", ws)
    history.capture(0)

    (ws / "a.txt").write_text("step one\n", encoding="utf-8")
    (ws / "b.txt").unlink()
    (ws / "c.txt").write_text("added\n", encoding="utf-8")
    history.capture(1)

    restored, deleted = history.undo()
    assert "a.txt" in restored and "b.txt" in restored
    assert "c.txt" in deleted
    assert (ws / "a.txt").read_text(encoding="utf-8") == "base\n"
    assert (ws / "b.txt").read_text(encoding="utf-8") == "delete me\n"
    assert not (ws / "c.txt").exists()
    assert history.cursor == 0

    restored, deleted = history.redo()
    assert (ws / "a.txt").read_text(encoding="utf-8") == "step one\n"
    assert not (ws / "b.txt").exists()
    assert (ws / "c.txt").read_text(encoding="utf-8") == "added\n"
    assert history.cursor == 1


def test_two_steps_move_one_step_at_a_time_and_stop_at_boundaries(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    target = ws / "n.txt"
    target.write_text("0\n", encoding="utf-8")
    history = SimpleCycleHistory(tmp_path / "state" / "snapshots", ws)
    history.capture(0)
    target.write_text("1\n", encoding="utf-8")
    history.capture(1)
    target.write_text("2\n", encoding="utf-8")
    history.capture(2)

    history.undo()
    assert target.read_text(encoding="utf-8") == "1\n"
    history.undo()
    assert target.read_text(encoding="utf-8") == "0\n"
    with pytest.raises(UndoUnavailable):
        history.undo()

    history.redo()
    assert target.read_text(encoding="utf-8") == "1\n"
    history.redo()
    assert target.read_text(encoding="utf-8") == "2\n"
    with pytest.raises(RedoUnavailable):
        history.redo()


def test_dirty_workspace_is_an_explicit_error_and_is_not_overwritten(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    (ws / "a.txt").write_text("base\n", encoding="utf-8")
    history = SimpleCycleHistory(tmp_path / "state" / "snapshots", ws)
    history.capture(0)
    (ws / "a.txt").write_text("step\n", encoding="utf-8")
    history.capture(1)
    cursor = history.cursor

    (ws / "a.txt").write_text("external edit\n", encoding="utf-8")
    with pytest.raises(UndoConflict) as exc:
        history.undo()
    assert exc.value.code == "undo_conflict"
    assert (ws / "a.txt").read_text(encoding="utf-8") == "external edit\n"
    assert history.cursor == cursor

    (ws / "a.txt").write_text("step\n", encoding="utf-8")
    (ws / "untracked.txt").write_text("new\n", encoding="utf-8")
    with pytest.raises(UndoConflict):
        history.undo()
    assert (ws / "untracked.txt").exists()
    assert (ws / "a.txt").read_text(encoding="utf-8") == "step\n"


def test_new_step_after_undo_discards_the_redo_branch(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    target = ws / "n.txt"
    target.write_text("0\n", encoding="utf-8")
    history = SimpleCycleHistory(tmp_path / "state" / "snapshots", ws)
    history.capture(0)
    target.write_text("1\n", encoding="utf-8")
    history.capture(1)
    history.undo()
    target.write_text("branch\n", encoding="utf-8")
    history.capture(2)
    with pytest.raises(RedoUnavailable):
        history.redo()
    assert target.read_text(encoding="utf-8") == "branch\n"


def test_state_is_atomic_and_a_new_instance_sees_the_same_cursor(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    target = ws / "n.txt"
    target.write_text("0\n", encoding="utf-8")
    root = tmp_path / "state" / "snapshots"
    history = SimpleCycleHistory(root, ws)
    history.capture(0)
    target.write_text("1\n", encoding="utf-8")
    history.capture(1)
    history.undo()

    reloaded = SimpleCycleHistory(root, ws)
    assert reloaded.cursor == 0
    assert [entry.step for entry in reloaded.entries] == [0, 1]
    assert reloaded.status()["can_redo"] is True
    # A torn index is never treated as an empty history.
    (root / "index.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(Exception):
        SimpleCycleHistory(root, ws)


def test_turn_without_undoable_step_reports_unavailable(tmp_path: Path, monkeypatch) -> None:
    from sqwidix import snapshot as snapshot_module

    ws = _workspace(tmp_path)
    (ws / "a.txt").write_text("x\n", encoding="utf-8")

    def fail(*_args, **_kwargs):
        raise OSError("boom")

    monkeypatch.setattr(snapshot_module, "create_snapshot", fail)
    cfg = Config(workspace=WorkspaceConfig(root=str(ws)), session=SessionConfig(dir=str(tmp_path / "sessions")),
                 model=ModelConfig(model="fake"), limits=Limits(steps=5, minutes=5))
    state = ChatReplState(cfg=cfg, deps=Deps(model=None), client=object())
    lines: list[str] = []
    _begin_cycle_turn(state, "sess-nosnapshot", lines.append)
    assert state.cycle_history is None
    assert lines and lines[0].startswith("snapshot_failed")


def test_chat_repl_undo_redo_restores_steps(tmp_path: Path) -> None:
    ws = _workspace(tmp_path)
    target = ws / "app.py"
    target.write_text("v=0\n", encoding="utf-8")
    cfg = Config(
        model=ModelConfig(model="fake-chat"),
        workspace=WorkspaceConfig(root=str(ws)),
        session=SessionConfig(dir=str(tmp_path / "sessions")),
        limits=Limits(steps=10, minutes=5),
    )

    class Model:
        def __init__(self) -> None:
            self.replies = iter([
                ModelReply(text='{"action": "write", "params": {"path": "app.py", "content": "v=1\\n"}}',
                           input_tokens=1, output_tokens=1),
                ModelReply(text='{"action": "finish", "params": {"summary": "done"}}',
                           input_tokens=1, output_tokens=1),
            ])

        def check(self) -> bool:
            return True

        def complete(self, messages: list[dict[str, str]]) -> ModelReply:
            return next(self.replies)

    seen: list[str] = []

    def out(text: str) -> None:
        if text.startswith("undo выполнен") or text.startswith("redo выполнен"):
            seen.append(target.read_text(encoding="utf-8"))

    # A turn has several protocol steps (model/verify/finish); walk back to the
    # baseline and then forward again, stopping at both boundaries.
    answer = iter(["change app.py", *["/undo"] * 8, *["/redo"] * 8, "/exit"])

    def input_fn(prompt: str) -> str:
        return next(answer) if prompt.startswith("sqwidix> ") else "y"

    code = run_chat_repl(cfg, Deps(model=Model(), approval_mode="always"), input_fn=input_fn,
                         out_fn=out, approval_mode="always", blocking_turn=True)
    assert code == 0
    assert "v=0\n" in seen, seen
    assert target.read_text(encoding="utf-8") == "v=1\n"
