"""TurnCheckpointStore path containment, atomic undo, and incomplete secret handling (SEC-14 / N7)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from harness.patch import TurnCheckpointStore
from harness.port import ToolError


def test_rollback_path_traversal_rejected(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    state = tmp_path / "state"
    outside = tmp_path / "outside.txt"
    outside.write_text("KEEP_ME", encoding="utf-8")
    (ws / "ok.txt").write_text("v1", encoding="utf-8")

    store = TurnCheckpointStore(state, ws)
    entry = store.save(1, ["ok.txt"])
    assert entry.complete is True

    # Tamper manifest to try escaping state_dir or workspace
    mf = store.root / entry.checkpoint_id / "manifest.json"
    data = json.loads(mf.read_text(encoding="utf-8"))
    data["files"] = [{"path": "../outside.txt", "existed": True, "blob": "../../outside.txt"}]
    mf.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(ToolError):
        store.undo(entry.checkpoint_id)
    assert outside.read_text(encoding="utf-8") == "KEEP_ME"

    with pytest.raises(ToolError):
        store.undo("../escape")

    # Tampered blob name traversal
    data["files"] = [{"path": "ok.txt", "existed": True, "blob": "../../outside.txt"}]
    mf.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ToolError):
        store.undo(entry.checkpoint_id)

    # Tampered manifest id mismatch
    data["id"] = "turn-9999-000"
    mf.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ToolError):
        store.undo(entry.checkpoint_id)


def test_turn_checkpoint_skips_secrets_without_crashing(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / ".env").write_text("SECRET=1", encoding="utf-8")
    (ws / "a.txt").write_text("hello", encoding="utf-8")
    store = TurnCheckpointStore(tmp_path / "state", ws)
    entry = store.save(1, [".env", "a.txt"])
    assert entry.files == ("a.txt",)
    assert entry.excluded == (".env",)
    assert entry.complete is False

    (ws / "a.txt").write_text("changed", encoding="utf-8")
    restored = store.undo(entry.checkpoint_id)
    assert restored == ["a.txt"]
    assert (ws / "a.txt").read_text(encoding="utf-8") == "hello"
