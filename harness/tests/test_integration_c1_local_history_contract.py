"""C1 integration regressions for local transactions, session boundaries and recovery.

All projects, generated indexes and injected I/O failures are confined to tmp_path.
The first two tests are positive controls for ordinary undo/redo and conflicts.
"""
from __future__ import annotations

import stat
from pathlib import Path

import pytest

from sqwidix import snapshot
from sqwidix.config import Config, ConfigError, SessionConfig, WorkspaceConfig, parse
from sqwidix.cycle import CycleProtocolError
from sqwidix.loop import Deps
from sqwidix.port import ToolError
from sqwidix.simple_cycle import SimpleCycleHistory, UndoConflict
from sqwidix.tui.chat_repl import ChatReplState, _handle_slash


def _history(tmp_path: Path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    root = tmp_path / "sessions" / "prior" / "snapshots"
    history = SimpleCycleHistory(root, workspace)
    for step in (0, 1):
        for name in ("a.txt", "b.txt"):
            (workspace / name).write_text(f"step{step}", encoding="utf-8")
            (workspace / name).chmod(0o600)
        history.capture(step)
    return workspace, root, history


def _assert_revision(workspace, root, history, step):
    assert [(workspace / p).read_text() for p in ("a.txt", "b.txt")] == [f"step{step}"] * 2
    assert history.cursor == step
    fresh = SimpleCycleHistory(root, workspace)
    assert fresh.cursor == step and fresh.entries == history.entries


def test_restart_round_trip(tmp_path):
    ws, root, hist = _history(tmp_path)
    hist.undo()
    _assert_revision(ws, root, hist, 0)
    reopened = SimpleCycleHistory(root, ws)
    reopened.redo()
    _assert_revision(ws, root, reopened, 1)


def test_owner_content_edit_is_preserved(tmp_path):
    ws, root, hist = _history(tmp_path)
    (ws / "a.txt").write_text("external note")
    with pytest.raises(UndoConflict):
        hist.undo()
    assert (ws / "a.txt").read_text() == "external note"
    assert (ws / "b.txt").read_text() == "step1"
    assert hist.cursor == SimpleCycleHistory(root, ws).cursor == 1


@pytest.mark.parametrize("action,original", [("undo", 1), ("redo", 0)])
def test_second_file_write_failure_is_recoverable(tmp_path, monkeypatch, action, original):
    ws, root, hist = _history(tmp_path)
    if action == "redo":
        hist.undo()
    write = snapshot.atomic_write_bytes
    rejected = []

    def fail_once(path, *args, **kwargs):
        if Path(path).name == "b.txt" and not rejected:
            rejected.append("b.txt")
            raise OSError("synthetic second-file write failure")
        return write(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(snapshot, "atomic_write_bytes", fail_once)
        with pytest.raises((OSError, ToolError, CycleProtocolError)):
            getattr(hist, action)()
    assert rejected == ["b.txt"]
    _assert_revision(ws, root, hist, original)
    getattr(hist, action)()
    _assert_revision(ws, root, hist, 1 - original)


def test_late_delete_failure_keeps_created_changed_and_missing_files_consistent(tmp_path, monkeypatch):
    ws, root, hist = _history(tmp_path)
    (ws / "a.txt").write_text("new revision")
    (ws / "b.txt").unlink()
    (ws / "c.txt").write_text("addition")
    hist.capture(2)
    unlink = snapshot.safe_unlink
    rejected = []

    def reject_delete(workspace, rel, **kwargs):
        if str(rel) == "c.txt" and not rejected:
            rejected.append("c.txt")
            raise OSError("synthetic delete failure")
        return unlink(workspace, rel, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(snapshot, "safe_unlink", reject_delete)
        with pytest.raises((OSError, ToolError, CycleProtocolError)):
            hist.undo()
    assert rejected == ["c.txt"]
    assert (ws / "a.txt").read_text() == "new revision"
    assert not (ws / "b.txt").exists()
    assert (ws / "c.txt").read_text() == "addition"
    assert hist.cursor == SimpleCycleHistory(root, ws).cursor == 2
    hist.undo()
    _assert_revision(ws, root, hist, 1)


@pytest.mark.parametrize("action,original", [("undo", 1), ("redo", 0)])
def test_failed_index_save_keeps_disk_memory_and_files_in_sync(tmp_path, monkeypatch, action, original):
    ws, root, hist = _history(tmp_path)
    if action == "redo":
        hist.undo()
    existing_index = hist.index_path.read_bytes()

    def fail(*args, **kwargs):
        raise OSError("synthetic index failure")

    with monkeypatch.context() as patch:
        patch.setattr(hist, "_save", fail)
        with pytest.raises((OSError, ToolError, CycleProtocolError)):
            getattr(hist, action)()
    assert hist.index_path.read_bytes() == existing_index
    _assert_revision(ws, root, hist, original)
    getattr(hist, action)()
    _assert_revision(ws, root, hist, 1 - original)


@pytest.mark.parametrize("stage", ["snapshot", "index"])
def test_failed_branch_capture_preserves_redo_and_never_reuses_abandoned_bytes(tmp_path, monkeypatch, stage):
    ws, root, hist = _history(tmp_path)
    hist.undo()
    (ws / "a.txt").write_text("abandoned revision")

    def fail(*args, **kwargs):
        raise OSError("synthetic branch capture failure")

    with monkeypatch.context() as patch:
        if stage == "index":
            patch.setattr(hist, "_save", fail)
        else:
            patch.setattr(snapshot, "create_snapshot", fail)
        with pytest.raises((OSError, ToolError, CycleProtocolError)):
            hist.capture(2)
    assert hist.status()["can_redo"] is True
    reopened = SimpleCycleHistory(root, ws)
    assert reopened.entries == hist.entries and hist.cursor == reopened.cursor == 0
    (ws / "a.txt").write_text("new revision")
    reopened.capture(2)
    reopened.undo()
    assert (ws / "a.txt").read_text() == "step0"
    reopened.redo()
    assert (ws / "a.txt").read_text() == "new revision"


def test_history_is_bound_to_the_original_project(tmp_path):
    ws, root, hist = _history(tmp_path)
    other = tmp_path / "second-project"
    other.mkdir()
    for name in ("a.txt", "b.txt"):
        (other / name).write_text("step1")
        (other / name).chmod(0o600)
    with pytest.raises((CycleProtocolError, UndoConflict, ToolError)):
        SimpleCycleHistory(root, other).undo()
    assert all((other / name).read_text() == "step1" for name in ("a.txt", "b.txt"))
    _assert_revision(ws, root, hist, 1)


def test_owner_mode_change_is_not_overwritten(tmp_path):
    ws, root, hist = _history(tmp_path)
    target = ws / "a.txt"
    target.chmod(0o640)
    with pytest.raises(UndoConflict):
        hist.undo()
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    _assert_revision(ws, root, hist, 1)


def test_mode_only_step_round_trips(tmp_path):
    ws, root, hist = _history(tmp_path)
    target = ws / "a.txt"
    target.chmod(0o640)
    hist.capture(2)
    hist.undo()
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    SimpleCycleHistory(root, ws).redo()
    assert stat.S_IMODE(target.stat().st_mode) == 0o640


def test_failed_resume_preserves_active_history_and_does_not_create_missing_session(tmp_path):
    ws, root, prior = _history(tmp_path)
    sessions = root.parent.parent
    cfg = Config(workspace=WorkspaceConfig(root=str(ws)), session=SessionConfig(dir=str(sessions)))
    state = ChatReplState(cfg=cfg, deps=Deps(model=None), client=object(),
                          active_session_id="prior", cycle_history=prior)
    messages = []
    _handle_slash(state, "/resume absent", messages.append)
    assert messages and state.active_session_id == "prior"
    assert state.cycle_history is not None and state.cycle_history.root == prior.root
    assert not (sessions / "absent").exists()
    _handle_slash(state, "/undo", messages.append)
    assert (ws / "a.txt").read_text() == "step0"


@pytest.mark.parametrize("value", [[], {}], ids=["array", "table"])
def test_invalid_profile_types_are_configuration_errors(value):
    with pytest.raises(ConfigError, match=r"\[cycle\]\.profile"):
        parse({"cycle": {"profile": value}})


def test_compensation_never_overwrites_a_new_owner_edit(tmp_path, monkeypatch):
    ws, root, hist = _history(tmp_path)
    write = snapshot.atomic_write_bytes

    def concurrent_edit(path, *args, **kwargs):
        if Path(path).name == "b.txt":
            (ws / "a.txt").write_text("new owner note")
            raise OSError("interrupted second write")
        return write(path, *args, **kwargs)

    monkeypatch.setattr(snapshot, "atomic_write_bytes", concurrent_edit)
    with pytest.raises(ToolError, match="неполный откат"):
        hist.undo()
    assert (ws / "a.txt").read_text() == "new owner note"
    assert (ws / "b.txt").read_text() == "step1"
    assert hist.cursor == SimpleCycleHistory(root, ws).cursor == 1
