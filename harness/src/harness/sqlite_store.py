"""Pure SQLite runtime store for the open-source harness: sessions, parts, stream,
resume checkpoints, local orchestration state, per-node sync/heartbeat and binding
receipts. Stdlib ``sqlite3`` only: no SQLAlchemy, asyncpg, psycopg or server package.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol, Self

from harness.safety import redact
from harness.session import CHECKPOINT_VERSION, SESSION_ID, Session

SCHEMA_VERSION = 1
DEFAULT_DB_NAME = "runtime.sqlite3"
NODE_ID = re.compile(r"^[A-Za-z0-9_\-]{1,64}$")
PRIVATE_FLEET_BRIDGES = frozenset({"persistent_worker.py"})
UNKNOWN_STATUS = "executing_unknown"
QUIESCENT_STATUS = "quiescent"

_FORBIDDEN_SCAN = re.compile(
    r"^\s*(?:from|import)\s+(?:asyncpg|psycopg\w*|sqlalchemy)\b"
    r"|postgres(?:ql)?://"
    r"|^\s*from\s+swarmdeck\.services\s+import\s+harness_bindings\b"
    r"|^\s*from\s+swarmdeck\.core\.models\b"
)


class StoreError(RuntimeError):
    """Fail-closed store error with a short code, never a secret or a raw payload."""


class BindingError(ValueError):
    """Invalid or conflicting binding/receipt transition."""


class SyncError(RuntimeError):
    """Transient or terminal failure of a peer exchange."""


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _clean(value: Any) -> Any:
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, Mapping):
        return {str(k): _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    return value


def _digest(value: Any) -> str:
    return hashlib.sha256(_json(value).encode("utf-8")).hexdigest()


def _valid_id(value: str, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise StoreError("invalid_id")
    return value


def _check_int(value: int, name: str) -> int:
    if type(value) is not int or value < 0:
        raise StoreError(f"invalid_{name}")
    return value


@dataclass(frozen=True)
class Binding:
    """Local-fleet binding identity; never carries tokens, goals, paths or secrets."""

    owner_id: str
    server_id: str
    task_id: str
    run_id: str
    chat_session_id: str
    runtime_session_id: str
    lease_id: str
    attempt_no: int
    run_epoch: int
    stop_epoch: int = 0
    restore_epoch: int = 0

    def __post_init__(self) -> None:
        for field in ("owner_id", "server_id", "task_id", "run_id", "chat_session_id",
                      "runtime_session_id", "lease_id"):
            value = getattr(self, field)
            if not isinstance(value, str) or not value or len(value) > 64 or ".." in value:
                raise BindingError("invalid_identity")
        for field in ("attempt_no", "run_epoch", "stop_epoch", "restore_epoch"):
            value = getattr(self, field)
            if type(value) is not int or not 0 <= value <= 9_223_372_036_854_775_807:
                raise BindingError("invalid_epoch")

    def binding_id(self) -> str:
        return _digest(asdict(self))


@dataclass(frozen=True)
class Receipt:
    receipt_id: str
    binding_id: str
    status: str
    observation_id: str | None
    created_at: float
    updated_at: float


class SQLiteStore:
    """One SQLite file per node: the current work and memory of that agent/node.

    The whole fleet lives in the private Postgres fleet; this store never reaches it.
    """

    def __init__(self, path: str | Path, node_id: str = "local", *, timeout: float = 30.0) -> None:
        self.node_id = _valid_id(node_id, NODE_ID)
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if not 0 < timeout <= 120:
            raise StoreError("invalid_timeout")
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), timeout=timeout, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=FULL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute(f"PRAGMA busy_timeout={int(timeout * 1000)}")
            version = int(self._conn.execute("PRAGMA user_version").fetchone()[0])
            if version > SCHEMA_VERSION:
                raise StoreError("unsupported_schema")
            self._create_schema()
            self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _create_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                node_id TEXT NOT NULL,
                task TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS parts (
                session_id TEXT NOT NULL REFERENCES sessions(session_id),
                seq INTEGER NOT NULL,
                kind TEXT NOT NULL,
                actor TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (session_id, seq)
            );
            CREATE TABLE IF NOT EXISTS stream_events (
                session_id TEXT NOT NULL REFERENCES sessions(session_id),
                seq INTEGER NOT NULL,
                kind TEXT NOT NULL,
                actor TEXT NOT NULL DEFAULT '',
                payload TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (session_id, seq)
            );
            CREATE TABLE IF NOT EXISTS checkpoints (
                session_id TEXT NOT NULL,
                version INTEGER NOT NULL,
                step INTEGER NOT NULL,
                state TEXT NOT NULL,
                digest TEXT NOT NULL,
                node_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                PRIMARY KEY (session_id, version)
            );
            CREATE TABLE IF NOT EXISTS local_state (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS nodes (
                node_id TEXT PRIMARY KEY,
                label TEXT NOT NULL DEFAULT '',
                last_seen REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS changes (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                origin_node TEXT NOT NULL,
                origin_seq INTEGER NOT NULL,
                kind TEXT NOT NULL,
                ref_id TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL,
                UNIQUE (origin_node, origin_seq)
            );
            CREATE TABLE IF NOT EXISTS applied_changes (
                origin_node TEXT NOT NULL,
                origin_seq INTEGER NOT NULL,
                applied_at REAL NOT NULL,
                PRIMARY KEY (origin_node, origin_seq)
            );
            CREATE TABLE IF NOT EXISTS sync_cursors (
                peer_id TEXT PRIMARY KEY,
                seq INTEGER NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS bindings (
                binding_id TEXT PRIMARY KEY,
                digest TEXT NOT NULL,
                payload TEXT NOT NULL,
                created_at REAL NOT NULL
            );
            CREATE TABLE IF NOT EXISTS receipts (
                receipt_id TEXT PRIMARY KEY,
                binding_id TEXT NOT NULL REFERENCES bindings(binding_id),
                status TEXT NOT NULL,
                observation_id TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL,
                UNIQUE (binding_id)
            );
            CREATE INDEX IF NOT EXISTS idx_changes_seq ON changes(seq);
            CREATE INDEX IF NOT EXISTS idx_checkpoints_latest ON checkpoints(session_id, version DESC);
            """
        )
        self._fts = True
        try:
            self._conn.executescript(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS runtime_fts USING fts5(
                    session_id UNINDEXED, ref_id UNINDEXED, body, tokenize='unicode61'
                );
                CREATE TRIGGER IF NOT EXISTS parts_ai AFTER INSERT ON parts BEGIN
                    INSERT INTO runtime_fts(session_id, ref_id, body)
                    VALUES(NEW.session_id, 'part:' || NEW.seq, NEW.payload);
                END;
                CREATE TRIGGER IF NOT EXISTS parts_ad AFTER DELETE ON parts BEGIN
                    DELETE FROM runtime_fts WHERE session_id=OLD.session_id AND ref_id='part:' || OLD.seq;
                END;
                CREATE TRIGGER IF NOT EXISTS stream_ai AFTER INSERT ON stream_events BEGIN
                    INSERT INTO runtime_fts(session_id, ref_id, body)
                    VALUES(NEW.session_id, 'stream:' || NEW.seq, NEW.payload);
                END;
                CREATE TRIGGER IF NOT EXISTS stream_ad AFTER DELETE ON stream_events BEGIN
                    DELETE FROM runtime_fts WHERE session_id=OLD.session_id AND ref_id='stream:' || OLD.seq;
                END;
                CREATE TRIGGER IF NOT EXISTS checkpoints_ai AFTER INSERT ON checkpoints BEGIN
                    INSERT INTO runtime_fts(session_id, ref_id, body)
                    VALUES(NEW.session_id, 'checkpoint:' || NEW.version, NEW.state);
                END;
                """
            )
        except sqlite3.OperationalError:
            self._fts = False

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # --- sessions, parts, stream, checkpoints ---
    def create_session(self, session_id: str, *, task: str = "", node_id: str | None = None,
                       now: float | None = None) -> dict[str, Any]:
        sid = _valid_id(session_id, SESSION_ID)
        node = _valid_id(node_id or self.node_id, NODE_ID)
        now = time.time() if now is None else float(now)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO sessions(session_id, node_id, task, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, ?)", (sid, node, _clean(str(task))[:1000], now, now))
            self._record_change("session", sid, {
                "session_id": sid, "node_id": node, "task": _clean(str(task))[:1000],
                "created_at": now, "updated_at": now,
            }, now=now)
        return self.get_session(sid) or {}

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
            return dict(row) if row is not None else None

    def list_sessions(self, status: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if status is None:
                rows = self._conn.execute("SELECT * FROM sessions ORDER BY session_id").fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM sessions WHERE status=? ORDER BY session_id",
                                          (status,)).fetchall()
            return [dict(row) for row in rows]

    def set_session_status(self, session_id: str, status: str, *, now: float | None = None) -> bool:
        if status not in {"active", "paused", "finished", "failed"}:
            raise StoreError("invalid_status")
        now = time.time() if now is None else float(now)
        with self._lock, self._conn:
            cur = self._conn.execute("UPDATE sessions SET status=?, updated_at=? WHERE session_id=?",
                                     (status, now, session_id))
            if cur.rowcount:
                self._record_change("session", session_id, {
                    "session_id": session_id, "status": status, "updated_at": now,
                }, now=now)
            return bool(cur.rowcount)

    def append_part(self, session_id: str, kind: str, actor: str, payload: Mapping[str, Any],
                    *, now: float | None = None) -> int:
        return self._append_event("parts", session_id, kind, actor, payload, now=now)

    def parts(self, session_id: str, since_seq: int = 0, limit: int = 1000) -> list[dict[str, Any]]:
        return self._events("parts", session_id, since_seq, limit)

    def append_stream(self, session_id: str, kind: str, payload: Mapping[str, Any],
                      *, now: float | None = None) -> int:
        return self._append_event("stream_events", session_id, kind, "", payload, now=now)

    def stream(self, session_id: str, since_seq: int = 0, limit: int = 1000) -> list[dict[str, Any]]:
        return self._events("stream_events", session_id, since_seq, limit)

    def _append_event(self, table: str, session_id: str, kind: str, actor: str,
                      payload: Mapping[str, Any], *, now: float | None) -> int:
        _valid_id(session_id, SESSION_ID)
        now = time.time() if now is None else float(now)
        clean = _clean(dict(payload))
        label = "part" if table == "parts" else "stream"
        with self._lock, self._conn:
            seq = int(self._conn.execute(
                f"SELECT COALESCE(MAX(seq), 0) + 1 FROM {table} WHERE session_id=?", (session_id,)).fetchone()[0])
            self._conn.execute(
                f"INSERT INTO {table}(session_id, seq, kind, actor, payload, created_at) VALUES(?,?,?,?,?,?)",
                (session_id, seq, str(kind)[:64], str(actor)[:64], _json(clean), now))
            self._record_change(label, f"{session_id}:{seq}", {
                "session_id": session_id, "seq": seq, "kind": str(kind)[:64], "actor": str(actor)[:64],
                "payload": clean, "created_at": now,
            }, now=now)
        return seq

    def _events(self, table: str, session_id: str, since_seq: int, limit: int) -> list[dict[str, Any]]:
        _check_int(since_seq, "cursor")
        if type(limit) is not int or not 1 <= limit <= 10_000:
            raise StoreError("invalid_limit")
        with self._lock:
            rows = self._conn.execute(
                f"SELECT * FROM {table} WHERE session_id=? AND seq>? ORDER BY seq LIMIT ?",
                (session_id, since_seq, limit)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item["payload"])
            result.append(item)
        return result

    def search(self, session_id: str, query: str, limit: int = 20) -> list[dict[str, str]]:
        """Local FTS5 memory over parts, stream and checkpoints; LIKE fallback without FTS5."""
        _valid_id(session_id, SESSION_ID)
        if not isinstance(query, str) or not query or len(query) > 200:
            raise StoreError("invalid_query")
        if type(limit) is not int or not 1 <= limit <= 100:
            raise StoreError("invalid_limit")
        with self._lock:
            if self._fts:
                phrase = '"' + query.replace('"', '""') + '"'
                rows = self._conn.execute(
                    "SELECT ref_id, body FROM runtime_fts WHERE runtime_fts MATCH ? AND session_id=? LIMIT ?",
                    (phrase, session_id, limit)).fetchall()
            else:
                like = f"%{query}%"
                rows = self._conn.execute(
                    "SELECT 'part:' || seq AS ref_id, payload AS body FROM parts "
                    "WHERE session_id=? AND payload LIKE ? UNION ALL "
                    "SELECT 'stream:' || seq AS ref_id, payload AS body FROM stream_events "
                    "WHERE session_id=? AND payload LIKE ? LIMIT ?",
                    (session_id, like, session_id, like, limit)).fetchall()
        return [{"ref_id": row["ref_id"], "body": row["body"]} for row in rows]

    def write_checkpoint(self, session_id: str, state: Mapping[str, Any], *, step: int | None = None,
                         node_id: str | None = None, now: float | None = None) -> int:
        sid = _valid_id(session_id, SESSION_ID)
        node = _valid_id(node_id or self.node_id, NODE_ID)
        now = time.time() if now is None else float(now)
        clean = _clean(dict(state))
        digest = _digest(clean)
        with self._lock, self._conn:
            version = int(self._conn.execute(
                "SELECT COALESCE(MAX(version), 0) + 1 FROM checkpoints WHERE session_id=?", (sid,)).fetchone()[0])
            value = int(step if step is not None else clean.get("step", 0))
            self._conn.execute(
                "INSERT INTO checkpoints(session_id, version, step, state, digest, node_id, created_at) "
                "VALUES(?,?,?,?,?,?,?)", (sid, version, value, _json(clean), digest, node, now))
            self._record_change("checkpoint", f"{sid}:{version}", {
                "session_id": sid, "version": version, "step": value, "state": clean,
                "digest": digest, "node_id": node, "created_at": now,
            }, now=now)
        return version

    def checkpoint_record(self, session_id: str, version: int | None = None) -> dict[str, Any] | None:
        with self._lock:
            if version is None:
                row = self._conn.execute(
                    "SELECT * FROM checkpoints WHERE session_id=? ORDER BY version DESC LIMIT 1",
                    (session_id,)).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT * FROM checkpoints WHERE session_id=? AND version=?", (session_id, version)).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["state"] = json.loads(result["state"])
            return result

    def read_checkpoint(self, session_id: str, version: int | None = None) -> dict[str, Any] | None:
        record = self.checkpoint_record(session_id, version)
        if record is None:
            return None
        return {**record["state"], "version": CHECKPOINT_VERSION,
                "checkpoint_version": record["version"], "checkpoint_digest": record["digest"],
                "node_id": record["node_id"]}

    def checkpoint_versions(self, session_id: str) -> list[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT version FROM checkpoints WHERE session_id=? ORDER BY version", (session_id,)).fetchall()
            return [int(row[0]) for row in rows]

    # --- local orchestration state, nodes, heartbeat ---
    def set_local_state(self, key: str, value: Any, *, now: float | None = None) -> None:
        if not isinstance(key, str) or not key or len(key) > 128:
            raise StoreError("invalid_state_key")
        now = time.time() if now is None else float(now)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO local_state(key, value, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at "
                "WHERE excluded.updated_at >= local_state.updated_at", (key, _json(_clean(value)), now))
            self._record_change("local_state", key, {"key": key, "value": _clean(value), "updated_at": now}, now=now)

    def get_local_state(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._conn.execute("SELECT value FROM local_state WHERE key=?", (key,)).fetchone()
            return json.loads(row[0]) if row is not None else default

    def heartbeat(self, node_id: str | None = None, *, label: str = "", now: float | None = None) -> float:
        node = _valid_id(node_id or self.node_id, NODE_ID)
        now = time.time() if now is None else float(now)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO nodes(node_id, label, last_seen) VALUES(?,?,?) "
                "ON CONFLICT(node_id) DO UPDATE SET label=excluded.label, last_seen=excluded.last_seen",
                (node, str(label)[:128], now))
        return now

    def nodes(self, *, stale_after: float = 60.0, now: float | None = None) -> list[dict[str, Any]]:
        if not 0 < stale_after < 10**9:
            raise StoreError("invalid_stale_after")
        now = time.time() if now is None else float(now)
        with self._lock:
            rows = self._conn.execute("SELECT * FROM nodes ORDER BY node_id").fetchall()
        return [{"node_id": row["node_id"], "label": row["label"], "last_seen": row["last_seen"],
                 "alive": now - float(row["last_seen"]) <= stale_after} for row in rows]

    # --- per-node sync ---
    def _record_change(self, kind: str, ref_id: str, payload: Mapping[str, Any], *, now: float) -> int:
        origin_seq = int(self._conn.execute(
            "SELECT COALESCE(MAX(origin_seq), 0) + 1 FROM changes WHERE origin_node=?",
            (self.node_id,)).fetchone()[0])
        cur = self._conn.execute(
            "INSERT INTO changes(origin_node, origin_seq, kind, ref_id, payload, created_at) VALUES(?,?,?,?,?,?)",
            (self.node_id, origin_seq, str(kind)[:32], str(ref_id)[:256], _json(_clean(payload)), now))
        return int(cur.lastrowid)

    def changes_since(self, seq: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        _check_int(seq, "cursor")
        if type(limit) is not int or not 1 <= limit <= 10_000:
            raise StoreError("invalid_limit")
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM changes WHERE seq>? ORDER BY seq LIMIT ?", (seq, limit)).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["payload"] = json.loads(item["payload"])
            result.append(item)
        return result

    def apply_changes(self, changes: Iterable[Mapping[str, Any]]) -> int:
        """Idempotent, append-only replication facts with last-writer-wins on mutable rows."""
        applied = 0
        with self._lock, self._conn:
            for change in changes:
                origin = _valid_id(str(change.get("origin_node", "")), NODE_ID)
                if origin == self.node_id:
                    continue
                origin_seq = int(change.get("origin_seq", 0))
                if origin_seq < 1:
                    raise StoreError("invalid_origin_seq")
                known = self._conn.execute(
                    "SELECT 1 FROM applied_changes WHERE origin_node=? AND origin_seq=?",
                    (origin, origin_seq)).fetchone()
                if known is not None:
                    continue
                payload = _clean(dict(change.get("payload") or {}))
                kind = str(change.get("kind", ""))
                self._apply_fact(kind, payload)
                now = time.time()
                self._conn.execute("INSERT INTO applied_changes(origin_node, origin_seq, applied_at) VALUES(?,?,?)",
                                   (origin, origin_seq, now))
                try:
                    self._conn.execute(
                        "INSERT INTO changes(origin_node, origin_seq, kind, ref_id, payload, created_at) "
                        "VALUES(?,?,?,?,?,?)", (origin, origin_seq, kind[:32],
                                               str(change.get("ref_id", ""))[:256], _json(payload), now))
                except sqlite3.IntegrityError:
                    pass
                applied += 1
        return applied

    def _apply_fact(self, kind: str, payload: Mapping[str, Any]) -> None:
        if kind == "session":
            sid = _valid_id(str(payload.get("session_id", "")), SESSION_ID)
            stamp = float(payload.get("updated_at", 0))
            self._conn.execute(
                "INSERT INTO sessions(session_id, node_id, task, status, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?) ON CONFLICT(session_id) DO UPDATE SET "
                "node_id=excluded.node_id, task=excluded.task, status=excluded.status, "
                "updated_at=excluded.updated_at WHERE excluded.updated_at >= sessions.updated_at",
                (sid, str(payload.get("node_id", "unknown"))[:64], str(payload.get("task", ""))[:1000],
                 str(payload.get("status", "active"))[:32], float(payload.get("created_at", stamp)), stamp))
        elif kind in {"part", "stream"}:
            table = "parts" if kind == "part" else "stream_events"
            sid = _valid_id(str(payload.get("session_id", "")), SESSION_ID)
            stamp = float(payload.get("created_at", 0))
            self._conn.execute(
                "INSERT OR IGNORE INTO sessions(session_id, node_id, task, created_at, updated_at) "
                "VALUES(?, 'unknown', '', ?, ?)", (sid, stamp, stamp))
            self._conn.execute(
                f"INSERT OR IGNORE INTO {table}(session_id, seq, kind, actor, payload, created_at) VALUES(?,?,?,?,?,?)",
                 (sid, int(payload.get("seq", 0)), str(payload.get("kind", ""))[:64],
                  str(payload.get("actor", ""))[:64], _json(payload.get("payload") or {}), stamp))
        elif kind == "checkpoint":
            sid = _valid_id(str(payload.get("session_id", "")), SESSION_ID)
            self._conn.execute(
                "INSERT OR IGNORE INTO checkpoints(session_id, version, step, state, digest, node_id, created_at) "
                "VALUES(?,?,?,?,?,?,?)", (sid, int(payload.get("version", 0)), int(payload.get("step", 0)),
                                          _json(payload.get("state") or {}), str(payload.get("digest", ""))[:64],
                                          str(payload.get("node_id", "unknown"))[:64],
                                          float(payload.get("created_at", 0))))
        elif kind == "local_state":
            key = str(payload.get("key", ""))
            if key and len(key) <= 128:
                stamp = float(payload.get("updated_at", 0))
                self._conn.execute(
                    "INSERT INTO local_state(key, value, updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at "
                    "WHERE excluded.updated_at >= local_state.updated_at",
                    (key, _json(payload.get("value")), stamp))

    def sync_cursor(self, peer_id: str) -> int:
        _valid_id(peer_id, NODE_ID)
        with self._lock:
            row = self._conn.execute("SELECT seq FROM sync_cursors WHERE peer_id=?", (peer_id,)).fetchone()
            return int(row[0]) if row is not None else 0

    def set_sync_cursor(self, peer_id: str, seq: int, *, now: float | None = None) -> None:
        _valid_id(peer_id, NODE_ID)
        _check_int(seq, "cursor")
        now = time.time() if now is None else float(now)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO sync_cursors(peer_id, seq, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(peer_id) DO UPDATE SET seq=excluded.seq, updated_at=excluded.updated_at "
                "WHERE excluded.seq >= sync_cursors.seq", (peer_id, seq, now))

    def sync_outbox(self, peer_id: str) -> int:
        _valid_id(peer_id, NODE_ID)
        value = self.get_local_state(f"sync.outbox.{peer_id}", 0)
        return int(value) if type(value) is int and value >= 0 else 0

    def set_sync_outbox(self, peer_id: str, seq: int, *, now: float | None = None) -> None:
        _valid_id(peer_id, NODE_ID)
        _check_int(seq, "cursor")
        now = time.time() if now is None else float(now)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT INTO local_state(key, value, updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at "
                "WHERE excluded.updated_at >= local_state.updated_at",
                (f"sync.outbox.{peer_id}", _json(seq), now))

    # --- snapshot = a consistent copy of the file ---
    def snapshot(self, destination: str | Path) -> Path:
        dest = Path(destination).expanduser().resolve()
        if dest == self.path:
            raise StoreError("snapshot_same_path")
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            target = sqlite3.connect(str(dest))
            try:
                self._conn.backup(target)
            finally:
                target.close()
        return dest

    def restore_from(self, source: str | Path) -> None:
        src = Path(source).expanduser().resolve()
        if not src.is_file():
            raise StoreError("missing_snapshot")
        if src == self.path:
            raise StoreError("snapshot_same_path")
        with self._lock, self._conn:
            origin = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
            try:
                origin.backup(self._conn)
            finally:
                origin.close()

    # --- SQLite-only binding receipts ---
    def bind(self, binding: Binding, *, now: float | None = None) -> str:
        now = time.time() if now is None else float(now)
        bid = binding.binding_id()
        with self._lock, self._conn:
            row = self._conn.execute("SELECT digest FROM bindings WHERE binding_id=?", (bid,)).fetchone()
            if row is not None and row[0] != bid:
                raise BindingError("binding_conflict")
            self._conn.execute("INSERT OR IGNORE INTO bindings(binding_id, digest, payload, created_at) VALUES(?,?,?,?)",
                               (bid, bid, _json(asdict(binding)), now))
        return bid

    def begin_execution(self, binding: Binding, *, now: float | None = None) -> tuple[Receipt, bool]:
        """Commit execution-unknown BEFORE the runtime starts; duplicates reuse the receipt."""
        now = time.time() if now is None else float(now)
        bid = self.bind(binding, now=now)
        with self._lock, self._conn:
            existing = self._receipt_row(bid)
            if existing is not None:
                return self._receipt(existing), False
            receipt_id = uuid.uuid4().hex
            self._conn.execute(
                "INSERT INTO receipts(receipt_id, binding_id, status, observation_id, created_at, updated_at) "
                "VALUES(?,?,?,?,?,?)", (receipt_id, bid, UNKNOWN_STATUS, None, now, now))
            self._record_change("receipt", receipt_id, {
                "receipt_id": receipt_id, "binding_id": bid, "status": UNKNOWN_STATUS,
                "created_at": now,
            }, now=now)
            row = self._receipt_row(bid)
            assert row is not None
            return self._receipt(row), True

    def recover(self, binding: Binding) -> Receipt | None:
        with self._lock:
            row = self._receipt_row(binding.binding_id())
            return self._receipt(row) if row is not None else None

    def acknowledge_quiescence(self, binding: Binding, receipt_id: str, observation_id: str, *,
                               exited: bool, inventory: Sequence[str], now: float | None = None) -> Receipt:
        """Physical quiescence evidence only; never changes session or task status."""
        if not exited or inventory is None or len(inventory) != 0 or not observation_id:
            raise BindingError("quiescence_not_confirmed")
        now = time.time() if now is None else float(now)
        bid = binding.binding_id()
        with self._lock, self._conn:
            row = self._receipt_row(bid)
            if row is None or row["receipt_id"] != receipt_id:
                raise BindingError("unknown_receipt")
            if row["status"] != UNKNOWN_STATUS:
                return self._receipt(row)
            self._conn.execute("UPDATE receipts SET status=?, observation_id=?, updated_at=? WHERE receipt_id=?",
                               (QUIESCENT_STATUS, observation_id[:64], now, receipt_id))
            self._record_change("receipt", receipt_id, {
                "receipt_id": receipt_id, "binding_id": bid, "status": QUIESCENT_STATUS,
                "observation_id": observation_id[:64], "updated_at": now,
            }, now=now)
            updated = self._receipt_row(bid)
            assert updated is not None
            return self._receipt(updated)

    def _receipt_row(self, binding_id: str) -> sqlite3.Row | None:
        return self._conn.execute("SELECT * FROM receipts WHERE binding_id=?", (binding_id,)).fetchone()

    @staticmethod
    def _receipt(row: sqlite3.Row) -> Receipt:
        return Receipt(row["receipt_id"], row["binding_id"], row["status"], row["observation_id"],
                       float(row["created_at"]), float(row["updated_at"]))


class SyncPeer(Protocol):
    """Injected transport; the store itself performs no network or filesystem calls to peers."""

    def push(self, changes: Sequence[Mapping[str, Any]], *, deadline: float) -> int: ...

    def pull(self, since: int, limit: int, *, deadline: float) -> tuple[int, list[dict[str, Any]]]: ...


@dataclass(frozen=True)
class SyncReport:
    pushed: int
    pulled: int
    cursor: int
    retries: int
    heartbeat: float


def sync_once(store: SQLiteStore, peer_id: str, peer: SyncPeer, *, limit: int = 200,
              timeout_s: float = 2.0, retries: int = 3, backoff_s: float = 0.0) -> SyncReport:
    """One bounded exchange: push local facts, pull remote facts, persist both cursors."""
    if not 0 < timeout_s <= 120 or type(retries) is not int or not 0 <= retries <= 10:
        raise StoreError("invalid_sync_policy")
    if not 0 <= backoff_s <= 1:
        raise StoreError("invalid_backoff")
    deadline = time.monotonic() + timeout_s
    for attempt in range(retries + 1):
        try:
            if time.monotonic() > deadline:
                raise SyncError("deadline")
            beat = store.heartbeat(now=time.time())
            outgoing = store.changes_since(store.sync_outbox(peer_id), limit)
            pushed = peer.push(outgoing, deadline=deadline)
            if outgoing:
                store.set_sync_outbox(peer_id, int(outgoing[-1]["seq"]))
            cursor, incoming = peer.pull(store.sync_cursor(peer_id), limit, deadline=deadline)
            pulled = store.apply_changes(incoming)
            store.set_sync_cursor(peer_id, max(cursor, store.sync_cursor(peer_id)))
            return SyncReport(pushed, pulled, store.sync_cursor(peer_id), attempt, beat)
        except SyncError:
            if attempt >= retries or time.monotonic() >= deadline:
                raise
            time.sleep(min(backoff_s, max(0.0, deadline - time.monotonic())))
    raise SyncError("exhausted")


class SQLiteSession(Session):
    """Runtime session whose journal and resume checkpoint live in SQLite.

    The JSON files are kept as a readable mirror for the existing CLI and tooling.
    """

    def __init__(self, base_dir: Path, session_id: str, store: SQLiteStore, *, node_id: str | None = None) -> None:
        super().__init__(base_dir, session_id)
        self.store = store
        self.node_id = node_id or store.node_id

    def create(self) -> Self:
        super().create()
        self.store.create_session(self.id, node_id=self.node_id)
        return self

    def write_checkpoint(self, state: dict[str, Any]) -> None:
        super().write_checkpoint(state)
        self.store.write_checkpoint(self.id, state, step=state.get("step"), node_id=self.node_id)

    def read_checkpoint(self) -> dict[str, Any]:
        checkpoint = self.store.read_checkpoint(self.id)
        if checkpoint is not None:
            return checkpoint
        return super().read_checkpoint()

    def append_step(self, record: dict[str, Any]) -> None:
        super().append_step(record)
        self.store.append_part(self.id, str(record.get("kind") or "step"),
                               str(record.get("agent") or "root"), record)

    def append_transcript(self, record: dict[str, Any]) -> None:
        super().append_transcript(record)
        self.store.append_stream(self.id, str(record.get("role") or "message"), record)


def sqlite_session_factory(store: SQLiteStore, *, node_id: str | None = None
                           ) -> Callable[[Path, str], SQLiteSession]:
    def factory(base_dir: Path, session_id: str) -> SQLiteSession:
        return SQLiteSession(base_dir, session_id, store, node_id=node_id)
    return factory


def scan_sqlite_only(root: str | Path) -> list[str]:
    """Short codes for Postgres/SQLAlchemy DB layers in the public runtime tree."""
    base = Path(root)
    findings: list[str] = []
    for path in sorted(base.rglob("*.py")):
        if any(part in {".git", "__pycache__", ".venv", "node_modules"} for part in path.parts):
            continue
        if path.name in PRIVATE_FLEET_BRIDGES:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            findings.append(f"{path.name}:unreadable")
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if _FORBIDDEN_SCAN.search(line):
                findings.append(f"{path.name}:{number}:forbidden_db_import")
    return findings


def assert_sqlite_only(root: str | Path) -> None:
    findings = scan_sqlite_only(root)
    if findings:
        raise StoreError("public_tree_has_non_sqlite_backend:" + ",".join(findings[:8]))
