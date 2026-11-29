"""SQLite-backed worktree: cross-node materialization and path safety."""

from __future__ import annotations

import pytest

from harness.distributed.errors import ValidationError
from harness.distributed.model import TaskSpec
from harness.distributed.store import SqliteStore
from harness.distributed.worktree import WorktreeManager


def make_store(tmp_path) -> SqliteStore:
    store = SqliteStore(tmp_path / "wt.sqlite")
    store.create_task(TaskSpec(task_id="job", role="coder", ram_mb=128, created_at=1.0), now=1.0)
    return store


def test_write_read_and_snapshot(tmp_path):
    store = make_store(tmp_path)
    manager = WorktreeManager(store, tmp_path / "node-a", node_id="node-a")
    digest = manager.write_file("job", "src/main.py", "print('hi')")
    assert digest.startswith("sha256:")
    assert manager.read_file("job", "src/main.py") == b"print('hi')"
    assert manager.snapshot("job") == {"src/main.py": digest}
    store.close()


def test_materialize_on_another_node_from_the_store(tmp_path):
    store = make_store(tmp_path)
    node_a = WorktreeManager(store, tmp_path / "node-a", node_id="node-a")
    node_a.write_file("job", "result.txt", "from-node-a")
    node_a.write_file("job", "nested/deep.txt", b"bytes")
    store.save_checkpoint("job", 4, {"payload": True}, now=2.0)

    node_b = WorktreeManager(store, tmp_path / "node-b", node_id="node-b")
    path = node_b.materialize("job")
    assert (path / "result.txt").read_bytes() == b"from-node-a"
    assert (path / "nested" / "deep.txt").read_bytes() == b"bytes"
    assert (path / "checkpoint.json").exists()
    assert node_b.read_file("job", "result.txt") == b"from-node-a"
    store.close()


def test_materialize_overwrites_stale_local_copy_with_durable_content(tmp_path):
    store = make_store(tmp_path)
    manager = WorktreeManager(store, tmp_path / "node", node_id="node")
    manager.write_file("job", "f.txt", "v1")
    (tmp_path / "node" / "job" / "f.txt").write_text("locally-tampered", encoding="utf-8")
    manager.materialize("job")
    assert (tmp_path / "node" / "job" / "f.txt").read_text(encoding="utf-8") == "v1"
    store.close()


def test_paths_are_validated_and_escapes_rejected(tmp_path):
    store = make_store(tmp_path)
    manager = WorktreeManager(store, tmp_path / "node", node_id="node")
    for bad in ("../escape", "/etc/passwd", "a/../../b", ""):
        with pytest.raises(ValidationError):
            manager.write_file("job", bad, "x")
    assert manager.snapshot("job") == {}
    store.close()


def test_read_missing_file_raises(tmp_path):
    store = make_store(tmp_path)
    manager = WorktreeManager(store, tmp_path / "node", node_id="node")
    with pytest.raises(ValidationError):
        manager.read_file("job", "nope.txt")
    store.close()


def test_cleanup_removes_local_and_durable(tmp_path):
    store = make_store(tmp_path)
    manager = WorktreeManager(store, tmp_path / "node", node_id="node")
    manager.write_file("job", "f.txt", "x")
    manager.cleanup("job")
    assert manager.snapshot("job") == {}
    assert not (tmp_path / "node" / "job").exists()
    store.close()