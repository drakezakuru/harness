"""H-SQLITE: pure SQLite хранилище — схема, чекпоинты, parts/stream, snapshot, binding, sync."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from harness.sqlite_store import (
    NODE_ID,
    PRIVATE_FLEET_BRIDGES,
    SCHEMA_VERSION,
    Binding,
    BindingError,
    SQLiteStore,
    StoreError,
    assert_sqlite_only,
    scan_sqlite_only,
)

OWNER = "11111111-1111-4111-8111-111111111111"
SERVER = "22222222-2222-4222-8222-222222222222"
TASK = "33333333-3333-4333-8333-333333333333"
RUN = "44444444-4444-4444-8444-444444444444"
CHAT = "55555555-5555-4555-8555-555555555555"
RUNTIME = "s-sqlite-1"
LEASE = "66666666-6666-4666-8666-666666666666"


@pytest.fixture
def store(tmp_path: Path) -> SQLiteStore:
    s = SQLiteStore(tmp_path / "node-a.sqlite3", "node-a")
    yield s
    if s._conn:
        s.close()


def binding(attempt: int = 1, epoch: int = 1) -> Binding:
    return Binding(OWNER, SERVER, TASK, RUN, CHAT, RUNTIME, LEASE, attempt, epoch)


def test_schema_is_idempotent_and_versioned(tmp_path: Path) -> None:
    path = tmp_path / "store.sqlite3"
    first = SQLiteStore(path, "node-a")
    first.create_session("s1", task="task")
    first.close()
    second = SQLiteStore(path, "node-a")
    assert second.get_session("s1")["task"] == "task"
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"sessions", "parts", "stream_events", "checkpoints", "local_state", "nodes",
            "changes", "applied_changes", "sync_cursors", "bindings", "receipts"} <= tables
    with sqlite3.connect(path) as conn:
        conn.execute(f"PRAGMA user_version={SCHEMA_VERSION + 1}")
    second.close()
    with pytest.raises(StoreError, match="unsupported_schema"):
        SQLiteStore(path, "node-a")


@pytest.mark.parametrize("bad_node", ["", "../escape", "x" * 65, "node with space"])
def test_node_ids_fail_closed(tmp_path: Path, bad_node: str) -> None:
    with pytest.raises(StoreError, match="invalid_id"):
        SQLiteStore(tmp_path / "bad.sqlite3", bad_node)


def test_sessions_parts_and_stream_are_ordered_and_redacted(store: SQLiteStore) -> None:
    assert store.create_session("s1", task="t")["status"] == "active"
    store.create_session("s1", task="changed by duplicate")
    assert store.get_session("s1")["task"] == "t"
    assert [row["session_id"] for row in store.list_sessions()] == ["s1"]
    assert store.set_session_status("s1", "paused") is True
    assert store.get_session("s1")["status"] == "paused"
    assert store.set_session_status("s1", "paused") is True

    assert store.append_part("s1", "step", "root", {"content": "ключ sk-ABCDEFGHIJKLMNOPQRSTUVWX"}) == 1
    assert store.append_part("s1", "report", "root", {"content": "ok"}) == 2
    assert store.append_stream("s1", "assistant", {"text": "password=hunter22hunter value"}) == 1
    assert store.append_stream("s1", "observation", {"text": "done"}) == 2
    parts = store.parts("s1")
    stream = store.stream("s1")
    assert [p["seq"] for p in parts] == [1, 2]
    assert [e["seq"] for e in stream] == [1, 2]
    assert "[секрет вырезан]" in parts[0]["payload"]["content"]
    assert "sk-ABCDEFGH" not in json.dumps(parts)
    assert "[секрет вырезан]" in stream[0]["payload"]["text"]
    assert "hunter22" not in json.dumps(stream)
    assert [p["seq"] for p in store.parts("s1", since_seq=1)] == [2]
    assert store.parts("s1", since_seq=2) == []
    with pytest.raises(StoreError, match="invalid_cursor"):
        store.parts("s1", since_seq=-1)


def test_local_fts5_search_covers_parts_stream_and_checkpoints(store: SQLiteStore) -> None:
    store.create_session("s1", task="t")
    store.append_part("s1", "step", "root", {"content": "important finding about alpha"})
    store.append_stream("s1", "assistant", {"text": "another beta observation"})
    store.write_checkpoint("s1", {"step": 1, "goal": "gamma plan"})
    hits = store.search("s1", "important")
    assert [row["ref_id"] for row in hits] == ["part:1"]
    assert {row["ref_id"] for row in store.search("s1", "beta")} == {"stream:1"}
    assert {row["ref_id"] for row in store.search("s1", "gamma")} == {"checkpoint:1"}
    assert store.search("s1", "нет-такого-слова") == []
    with pytest.raises(StoreError, match="invalid_query"):
        store.search("s1", "")


def test_checkpoints_are_versioned_immutable_and_redacted(store: SQLiteStore) -> None:
    state1 = {"step": 3, "goal": "t", "messages": [{"role": "user", "content": "sk-ABCDEFGHIJKLMNOPQRSTUVWX"}]}
    state2 = {"step": 7, "goal": "t", "messages": []}
    assert store.write_checkpoint("s1", state1) == 1
    assert store.write_checkpoint("s1", state2) == 2
    assert store.checkpoint_versions("s1") == [1, 2]
    latest = store.checkpoint_record("s1")
    assert latest is not None and latest["step"] == 7 and latest["version"] == 2
    first = store.checkpoint_record("s1", 1)
    assert first is not None and first["state"]["messages"][0]["content"] == "[секрет вырезан]"
    assert store.read_checkpoint("s1")["step"] == 7
    assert store.read_checkpoint("s1")["checkpoint_digest"] == latest["digest"]
    assert store.read_checkpoint("no-such") is None
    assert store.read_checkpoint("s1", version=99) is None
    with sqlite3.connect(store.path) as conn:
        rows = conn.execute("SELECT state FROM checkpoints WHERE session_id='s1' ORDER BY version").fetchall()
    assert all("sk-ABCDEFGH" not in row[0] for row in rows)


def test_local_state_last_writer_wins_and_heartbeat(store: SQLiteStore) -> None:
    store.set_local_state("cursor", 3, now=10.0)
    store.set_local_state("cursor", 2, now=9.0)
    assert store.get_local_state("cursor") == 3
    assert store.get_local_state("missing", "default") == "default"
    store.set_local_state("cursor", 4, now=11.0)
    assert store.get_local_state("cursor") == 4

    store.heartbeat("node-a", now=100.0, label="alpha")
    store.heartbeat("node-b", now=102.0)
    alive = store.nodes(now=110.0, stale_after=20.0)
    assert {row["node_id"]: row["alive"] for row in alive} == {"node-a": True, "node-b": True}
    stale = store.nodes(now=200.0, stale_after=20.0)
    assert all(not row["alive"] for row in stale)
    assert store.heartbeat(now=210.0) == 210.0
    assert [row["node_id"] for row in store.nodes(now=220.0) if row["alive"]] == ["node-a"]
    with pytest.raises(StoreError, match="invalid_stale_after"):
        store.nodes(stale_after=0)


def test_snapshot_is_standalone_file_copy_and_survives_original_loss(tmp_path: Path) -> None:
    original = tmp_path / "nodes" / "a.sqlite3"
    store = SQLiteStore(original, "node-a")
    store.create_session("s1", task="important")
    store.write_checkpoint("s1", {"step": 9, "goal": "important"})
    snap = store.snapshot(tmp_path / "snapshots" / "s1.sqlite3")
    assert snap.is_file() and snap.stat().st_size > 0
    with sqlite3.connect(snap) as conn:
        assert conn.execute("SELECT step FROM checkpoints WHERE session_id='s1'").fetchone()[0] == 9

    store.write_checkpoint("s1", {"step": 99, "goal": "important"})
    store.close()
    original.unlink()
    recovered = SQLiteStore(tmp_path / "nodes" / "a.sqlite3", "node-a")
    recovered.restore_from(snap)
    assert recovered.read_checkpoint("s1")["step"] == 9
    assert recovered.get_session("s1")["task"] == "important"
    recovered.close()
    with pytest.raises(StoreError, match="snapshot_same_path"):
        recovered_path = SQLiteStore(tmp_path / "same.sqlite3", "node-a")
        recovered_path.snapshot(recovered_path.path)
        recovered_path.close()
    with pytest.raises(StoreError, match="missing_snapshot"):
        recovered = SQLiteStore(tmp_path / "missing-snap.sqlite3", "node-a")
        recovered.restore_from(tmp_path / "net.sqlite3")
        recovered.close()


def test_binding_receipts_are_idempotent_and_fail_closed(store: SQLiteStore) -> None:
    b = binding()
    assert store.recover(b) is None
    receipt, first = store.begin_execution(b, now=10.0)
    assert first is True and receipt.status == "executing_unknown"
    duplicate, again = store.begin_execution(b, now=11.0)
    assert again is False and duplicate == receipt
    recovered = store.recover(b)
    assert recovered is not None and recovered.status == "executing_unknown"

    with pytest.raises(BindingError, match="quiescence_not_confirmed"):
        store.acknowledge_quiescence(b, receipt.receipt_id, "obs-1", exited=True, inventory=["child-1"])
    with pytest.raises(BindingError, match="unknown_receipt"):
        store.acknowledge_quiescence(b, "other", "obs-1", exited=True, inventory=[])
    with pytest.raises(BindingError, match="quiescence_not_confirmed"):
        store.acknowledge_quiescence(b, receipt.receipt_id, "obs-1", exited=False, inventory=[])

    done = store.acknowledge_quiescence(b, receipt.receipt_id, "obs-1", exited=True, inventory=[])
    assert done.status == "quiescent" and done.observation_id == "obs-1"
    repeated = store.acknowledge_quiescence(b, receipt.receipt_id, "obs-2", exited=True, inventory=[])
    assert repeated == done
    assert store.get_session("s1") is None
    assert store.bind(b) == b.binding_id()

    other = binding(attempt=2, epoch=2)
    second, fresh = store.begin_execution(other)
    assert fresh is True and second.receipt_id != receipt.receipt_id
    with pytest.raises(BindingError, match="invalid_identity"):
        Binding("", SERVER, TASK, RUN, CHAT, RUNTIME, LEASE, 1, 1)


def test_apply_changes_is_idempotent_and_ignores_own_origin(store: SQLiteStore, tmp_path: Path) -> None:
    peer = SQLiteStore(tmp_path / "node-b.sqlite3", "node-b")
    peer.create_session("s2", task="remote", now=20.0)
    peer.write_checkpoint("s2", {"step": 5, "goal": "remote"}, now=21.0)
    peer.append_part("s2", "step", "root", {"content": "remote"}, now=22.0)
    peer.set_local_state("fleet", {"key": 1}, now=23.0)
    changes = peer.changes_since()
    assert store.apply_changes(changes) == len(changes)
    assert store.apply_changes(changes) == 0
    assert store.apply_changes(store.changes_since()) == 0
    assert store.read_checkpoint("s2")["step"] == 5
    assert store.parts("s2")[0]["payload"] == {"content": "remote"}
    assert store.get_local_state("fleet") == {"key": 1}
    assert store.sync_cursor("peer") == 0
    store.set_sync_cursor("peer", 7, now=30.0)
    store.set_sync_cursor("peer", 3, now=31.0)
    assert store.sync_cursor("peer") == 7
    with pytest.raises(StoreError, match="invalid_origin_seq"):
        store.apply_changes([{"origin_node": "node-b", "origin_seq": 0, "kind": "local_state", "payload": {}}])
    peer.close()


def test_explain_uses_indexes_for_hot_queries(store: SQLiteStore) -> None:
    store.create_session("s1", task="t")
    store.append_part("s1", "step", "root", {"a": 1})
    store.write_checkpoint("s1", {"step": 1})
    with sqlite3.connect(store.path) as conn:
        plans = [
            conn.execute("EXPLAIN QUERY PLAN SELECT * FROM parts WHERE session_id=? AND seq>? ORDER BY seq",
                         ("s1", 0)).fetchall(),
            conn.execute("EXPLAIN QUERY PLAN SELECT * FROM checkpoints WHERE session_id=? ORDER BY version DESC LIMIT 1",
                         ("s1",)).fetchall(),
            conn.execute("EXPLAIN QUERY PLAN SELECT * FROM changes WHERE seq>? ORDER BY seq LIMIT ?",
                         (0, 200)).fetchall(),
        ]
    for plan in plans:
        details = " ".join(str(row[3]) for row in plan)
        assert "SCAN" not in details.upper(), details


def test_public_tree_has_no_postgres_or_sqlalchemy(store: SQLiteStore, tmp_path: Path) -> None:
    public = Path(__file__).resolve().parents[1] / "src" / "harness"
    assert scan_sqlite_only(public) == []
    assert_sqlite_only(public)
    assert store.node_id == "node-a"

    bad = tmp_path / "bad-tree"
    bad.mkdir()
    for name, text in (("async.py", "import asyncpg\n"), ("pg.py", "db = 'postgresql://host'\n"),
                       ("orm.py", "from sqlalchemy import create_engine\n")):
        (bad / name).write_text(text, encoding="utf-8")
    findings = scan_sqlite_only(bad)
    assert len(findings) == 3 and all(item.endswith(":forbidden_db_import") for item in findings)
    with pytest.raises(StoreError, match="public_tree_has_non_sqlite_backend"):
        assert_sqlite_only(bad)

    bridge_dir = tmp_path / "bridges"
    bridge_dir.mkdir()
    bridge_name = next(iter(PRIVATE_FLEET_BRIDGES))
    (bridge_dir / bridge_name).write_text("from swarmdeck.services import harness_bindings\n", encoding="utf-8")
    assert scan_sqlite_only(bridge_dir) == []
    (bridge_dir / "visible.py").write_text("from swarmdeck.services import harness_bindings\n", encoding="utf-8")
    assert scan_sqlite_only(bridge_dir) == ["visible.py:1:forbidden_db_import"]
    assert NODE_ID.fullmatch("node-a") is not None
