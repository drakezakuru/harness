"""H-SQLITE: Runtime на SQLite — resume после обрыва, snapshot, multi-node sync и heartbeat."""

from __future__ import annotations

import json
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from conftest import FakeBridge, FakeModel, act, make_config, make_deps

from sqwidix.loop import resume_task, run_task
from sqwidix.model import ModelError
from sqwidix.session import SessionError
from sqwidix.sqlite_store import (
    SQLiteStore,
    SyncError,
    SyncPeer,
    sqlite_session_factory,
    sync_once,
)


class MemoryPeer:
    """Injected in-memory transport: no network, no provider, bounded by deadline."""

    def __init__(self, remote: SQLiteStore, *, fail_first: int = 0, stall_s: float = 0.0) -> None:
        self.remote, self.fail_first, self.stall_s = remote, fail_first, stall_s
        self.pushes = 0
        self.pulls = 0

    def _check(self, deadline: float) -> None:
        if self.stall_s:
            time.sleep(self.stall_s)
        if time.monotonic() > deadline:
            raise SyncError("deadline")

    def push(self, changes: Sequence[Mapping[str, Any]], *, deadline: float) -> int:
        self.pushes += 1
        self._check(deadline)
        if self.fail_first:
            self.fail_first -= 1
            raise SyncError("transient")
        return self.remote.apply_changes(changes)

    def pull(self, since: int, limit: int, *, deadline: float) -> tuple[int, list[dict[str, Any]]]:
        self.pulls += 1
        self._check(deadline)
        changes = self.remote.changes_since(since, limit)
        return (int(changes[-1]["seq"]) if changes else since), list(changes)


def checkpoint_from_file(path: Path, sid: str = "s1") -> dict[str, Any]:
    return json.loads((path / sid / "checkpoint.json").read_text(encoding="utf-8"))


def _read_parts(cfg, count):
    # Distinct meaningful results keep repetition policy out of this persistence fixture.
    ws = Path(cfg.workspace.root)
    ws.mkdir(parents=True, exist_ok=True)
    for i in range(count):
        (ws / f"part-{i}.txt").write_text(f"part {i}")
    return [act("read", path=f"part-{i}.txt") for i in range(count)]


def test_runtime_writes_checkpoints_parts_and_stream_to_sqlite(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "runtime.sqlite3", "node-a")
    cfg = make_config(tmp_path, limits={"no_progress_steps": 40})
    model = FakeModel(_read_parts(cfg, 11) + [act("finish", summary="ok")])
    deps, _ = make_deps(model, FakeBridge(), session_factory=sqlite_session_factory(store))
    report = run_task(cfg, deps, "задача", "s1")
    assert report.stop_reason == "finish"
    assert store.get_session("s1") is not None
    assert store.checkpoint_versions("s1") == [1, 2]
    assert store.checkpoint_record("s1", 1)["step"] == 10
    assert store.read_checkpoint("s1")["finished"] is True
    assert store.read_checkpoint("s1")["step"] == 12
    assert len(store.parts("s1")) >= 12
    assert len(store.stream("s1")) >= 12
    assert checkpoint_from_file(Path(cfg.session.dir))["step"] == 12
    store.close()


def test_resume_survives_provider_outage_and_node_restart(tmp_path: Path) -> None:
    # no-progress guard — максимум: сценарий про обрыв провайдера и чекпоинты.
    cfg = make_config(tmp_path, model={"input_usd_per_mtok": 1_000_000.0},
                      limits={"no_progress_steps": 40})
    first = SQLiteStore(tmp_path / "a.sqlite3", "node-a")
    script = _read_parts(cfg, 12) + [ModelError("network outage")]
    deps, _ = make_deps(FakeModel(script, tokens=(1, 0)), FakeBridge(),
                        session_factory=sqlite_session_factory(first))
    run = run_task(cfg, deps, "переживи обрыв", "s1")
    assert run.stop_reason == "model_error"
    assert first.read_checkpoint("s1")["step"] == 12
    assert first.read_checkpoint("s1")["finished"] is False

    snap = first.snapshot(tmp_path / "snapshots" / "s1.sqlite3")
    first.close()
    second = SQLiteStore(tmp_path / "b.sqlite3", "node-b")
    second.restore_from(snap)
    assert second.read_checkpoint("s1")["node_id"] == "node-a"

    # Source of truth is SQLite: the JSON checkpoint is gone on the new node.
    (Path(cfg.session.dir) / "s1" / "checkpoint.json").unlink()
    model = FakeModel([act("finish", summary="дошёл после обрыва")], tokens=(1, 0))
    deps2, _ = make_deps(model, FakeBridge(), session_factory=sqlite_session_factory(second, node_id="node-b"))
    resumed = resume_task(cfg, deps2, "s1")
    assert (resumed.stop_reason, resumed.summary, resumed.steps) == ("finish", "дошёл после обрыва", 13)
    assert resumed.usd == pytest.approx(13.0)
    assert sum(1 for m in model.calls[0] if m["role"] == "assistant") == 12
    assert "возобновлён" in model.calls[0][-1]["content"]
    final = second.read_checkpoint("s1")
    assert final is not None and final["step"] == 13 and final["node_id"] == "node-b"
    second.close()


def test_resume_without_any_sqlite_checkpoint_still_uses_json(tmp_path: Path) -> None:
    store = SQLiteStore(tmp_path / "empty.sqlite3", "node-a")
    cfg = make_config(tmp_path)
    deps, _ = make_deps(FakeModel([act("finish", summary="ok")]), FakeBridge())
    run_task(cfg, deps, "t", "json-only")
    resumed_deps, _ = make_deps(FakeModel([act("finish", summary="again")]), FakeBridge(),
                               session_factory=sqlite_session_factory(store))
    with pytest.raises(SessionError, match="завершена штатно"):
        resume_task(cfg, resumed_deps, "json-only")
    assert store.read_checkpoint("json-only") is None
    store.close()


def test_multi_node_sync_pulls_checkpoint_and_returns_local_state(tmp_path: Path) -> None:
    node_a = SQLiteStore(tmp_path / "a.sqlite3", "node-a")
    node_b = SQLiteStore(tmp_path / "b.sqlite3", "node-b")
    node_a.create_session("s1", task="target")
    node_a.write_checkpoint("s1", {"step": 4, "goal": "target"})
    node_b.set_local_state("orchestration", {"queue": ["task-1"]}, now=5.0)

    peer_b = MemoryPeer(node_b)
    report = sync_once(node_a, "peer-b", peer_b, timeout_s=1.0, retries=1)
    assert (report.pushed, report.pulled, report.retries) == (2, 1, 0)
    assert node_a.read_checkpoint("s1")["step"] == 4
    assert node_a.get_local_state("orchestration") == {"queue": ["task-1"]}
    assert peer_b.pushes == 1 and peer_b.pulls == 1

    peer_a = MemoryPeer(node_a)
    report2 = sync_once(node_b, "peer-a", peer_a, timeout_s=1.0, retries=1)
    assert node_b.sync_outbox("peer-a") == 3
    assert node_b.read_checkpoint("s1")["step"] == 4
    before = (node_b.sync_cursor("peer-a"), node_b.sync_outbox("peer-a"))
    again = sync_once(node_b, "peer-a", peer_a, timeout_s=1.0, retries=1)
    assert (again.pushed, again.pulled) == (0, 0)
    assert (node_b.sync_cursor("peer-a"), node_b.sync_outbox("peer-a")) == before
    assert report2.cursor == again.cursor
    assert node_b.nodes(now=1e12, stale_after=1)[0]["node_id"] == "node-b"
    node_a.close()
    node_b.close()


def test_sync_retries_transient_errors_and_enforces_timeout(tmp_path: Path) -> None:
    node_a = SQLiteStore(tmp_path / "a.sqlite3", "node-a")
    node_b = SQLiteStore(tmp_path / "b.sqlite3", "node-b")
    node_a.create_session("s1")
    flaky = MemoryPeer(node_b, fail_first=2)
    report = sync_once(node_a, "peer-b", flaky, timeout_s=1.0, retries=3)
    assert report.retries == 2 and flaky.pushes == 3

    slow = MemoryPeer(node_b, stall_s=0.05)
    cursor_before = node_a.sync_cursor("peer-b")
    with pytest.raises(SyncError, match="deadline"):
        sync_once(node_a, "peer-b", slow, timeout_s=0.01, retries=0)
    assert node_a.sync_cursor("peer-b") == cursor_before
    node_a.close()
    node_b.close()


def test_sync_peer_protocol_is_implemented_by_memory_peer(tmp_path: Path) -> None:
    node_a = SQLiteStore(tmp_path / "a.sqlite3", "node-a")
    node_b = SQLiteStore(tmp_path / "b.sqlite3", "node-b")
    peer: SyncPeer = MemoryPeer(node_b)
    assert peer.push([], deadline=1e12) == 0
    assert peer.pull(0, 10, deadline=1e12)[1] == []
    node_a.close()
    node_b.close()
