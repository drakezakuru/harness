"""Durable SQLite store for distributed tasks, leases, checkpoints and worktrees.

One file is the shared truth across orchestrator restarts and nodes. SQLite (the
standard library driver) is used deliberately: the task asks for cross-node resume
from SQLite + worktree, and no second task queue/backend is introduced.

Invariants enforced here:

* ``create_task`` is idempotent for an identical spec and refuses a conflicting
  re-submission (restart never silently duplicates or rewrites a task);
* ``claim_effect`` is a durable exactly-once marker per ``(task, step)``;
* only one active lease per task can exist; epochs only move forward (fencing);
* a checkpoint only advances: a stale worker reporting an older step is ignored,
  so a fenced attempt cannot move the durable resume cursor backwards.
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from harness.distributed.errors import DuplicateTaskError, StoreError
from harness.distributed.model import (
    Lease,
    LeaseState,
    TaskSpec,
    TaskState,
    TaskView,
)

_UNSET = object()


def _spec_json(spec: TaskSpec) -> str:
    return json.dumps(asdict(spec), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _view(row: sqlite3.Row | tuple) -> TaskView:
    # Column order is fixed by _TASK_COLUMNS below.
    (task_id, state, spec_json, attempts, node_id, lease_id, lease_epoch, reason, resume_from, updated_at) = row
    spec = TaskSpec(**json.loads(spec_json))
    return TaskView(
        spec=spec,
        state=TaskState(state),
        attempts=int(attempts),
        node_id=node_id,
        lease_id=lease_id,
        lease_epoch=int(lease_epoch),
        reason=reason,
        resume_from=int(resume_from),
        updated_at=float(updated_at),
    )


_TASK_COLUMNS = "task_id, state, spec, attempts, node_id, lease_id, lease_epoch, reason, resume_from, updated_at"

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    spec TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    node_id TEXT,
    lease_id TEXT,
    lease_epoch INTEGER NOT NULL DEFAULT 0,
    reason TEXT,
    resume_from INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS leases (
    lease_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    node_id TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    issued_at REAL NOT NULL,
    expires_at REAL NOT NULL,
    ram_mb INTEGER NOT NULL,
    state TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS leases_task_state ON leases(task_id, state);
CREATE UNIQUE INDEX IF NOT EXISTS leases_one_active ON leases(task_id) WHERE state = 'active';
CREATE TABLE IF NOT EXISTS checkpoints (
    task_id TEXT PRIMARY KEY,
    step INTEGER NOT NULL,
    payload TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS effects (
    task_id TEXT NOT NULL,
    step_id TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (task_id, step_id)
);
CREATE TABLE IF NOT EXISTS worktree_files (
    task_id TEXT NOT NULL,
    rel_path TEXT NOT NULL,
    content BLOB NOT NULL,
    sha256 TEXT NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY (task_id, rel_path)
);
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    kind TEXT NOT NULL,
    task_id TEXT,
    node_id TEXT,
    detail TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (
    task_id TEXT PRIMARY KEY,
    usd REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS cancelled_subtrees (
    task_id TEXT PRIMARY KEY
);
"""


class SqliteStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    @contextmanager
    def write_transaction(self):
        """Serialize read/check/write sequences across SQLite connections."""
        with self._lock:
            if self._conn.in_transaction:
                yield
                return
            self._conn.execute("BEGIN IMMEDIATE")
            with self._conn:
                yield

    # ---- tasks -----------------------------------------------------------------
    def create_task(self, spec: TaskSpec, *, now: float) -> TaskView:
        if not isinstance(spec, TaskSpec):
            raise StoreError("spec:invalid")
        payload = _spec_json(spec)
        with self.write_transaction():
            row = self._conn.execute(
                f"SELECT {_TASK_COLUMNS} FROM tasks WHERE task_id = ?", (spec.task_id,)
            ).fetchone()
            if row is not None:
                existing = _view(row)
                if _spec_json(existing.spec) != payload:
                    raise DuplicateTaskError("task_id:conflict")
                return existing
            self._conn.execute(
                "INSERT INTO tasks (task_id, state, spec, attempts, node_id, lease_id, lease_epoch, reason,"
                " resume_from, updated_at) VALUES (?, ?, ?, 0, NULL, NULL, 0, NULL, 0, ?)",
                (spec.task_id, TaskState.PENDING.value, payload, float(now)),
            )
            self._event_locked("task.submitted", spec.task_id, None, {"role": spec.role}, now=now)
            return self.require_task(spec.task_id)

    def get_task(self, task_id: str) -> TaskView | None:
        with self._lock:
            row = self._conn.execute(
                f"SELECT {_TASK_COLUMNS} FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return None if row is None else _view(row)

    def require_task(self, task_id: str) -> TaskView:
        view = self.get_task(task_id)
        if view is None:
            raise StoreError("task:not_found")
        return view

    def list_tasks(self, states: set[TaskState] | frozenset[TaskState] | None = None) -> list[TaskView]:
        with self._lock:
            rows = self._conn.execute(
                f"SELECT {_TASK_COLUMNS} FROM tasks ORDER BY json_extract(spec, '$.created_at'), task_id"
            ).fetchall()
        views = [_view(row) for row in rows]
        if states is None:
            return views
        wanted = set(states)
        return [view for view in views if view.state in wanted]

    def task_ids(self) -> list[str]:
        with self._lock:
            return [r[0] for r in self._conn.execute("SELECT task_id FROM tasks ORDER BY task_id").fetchall()]

    def mark_subtree_cancelled(self, task_id: str) -> None:
        with self.write_transaction():
            self._conn.execute("INSERT OR IGNORE INTO cancelled_subtrees VALUES (?)", (task_id,))

    def subtree_cancelled(self, task_id: str) -> bool:
        with self._lock:
            return self._conn.execute(
                """WITH RECURSIVE ancestors(id) AS (
                       VALUES (?) UNION
                       SELECT json_extract(tasks.spec, '$.parent_id')
                         FROM tasks JOIN ancestors ON tasks.task_id = ancestors.id
                   ) SELECT 1 FROM cancelled_subtrees JOIN ancestors ON task_id = id LIMIT 1""",
                (task_id,),
            ).fetchone() is not None

    def descendants(self, task_id: str) -> list[str]:
        """All transitive children via ``parent_id`` (cycle-safe). The seed is not included."""
        with self._lock:
            rows = self._conn.execute("SELECT task_id, json_extract(spec, '$.parent_id') FROM tasks").fetchall()
        children: dict[str, list[str]] = {}
        for child, parent in rows:
            if parent:
                children.setdefault(parent, []).append(child)
        found: list[str] = []
        seen = {task_id}
        stack = list(children.get(task_id, ()))
        while stack:
            node = stack.pop()
            if node in seen:
                continue
            seen.add(node)
            found.append(node)
            stack.extend(children.get(node, ()))
        return found

    def update_task(
        self,
        task_id: str,
        *,
        state: TaskState | object = _UNSET,
        node_id: str | None | object = _UNSET,
        lease_id: str | None | object = _UNSET,
        lease_epoch: int | object = _UNSET,
        reason: str | None | object = _UNSET,
        resume_from: int | object = _UNSET,
        attempts: int | object = _UNSET,
        now: float,
    ) -> TaskView:
        fields: list[str] = []
        values: list[Any] = []
        for column, value in (
            ("state", state), ("node_id", node_id), ("lease_id", lease_id),
            ("lease_epoch", lease_epoch), ("reason", reason), ("resume_from", resume_from),
            ("attempts", attempts),
        ):
            if value is _UNSET:
                continue
            if column == "state" and not isinstance(value, TaskState):
                raise StoreError("state:invalid")
            fields.append(f"{column} = ?")
            values.append(value.value if isinstance(value, TaskState) else value)
        if not fields:
            return self.require_task(task_id)
        fields.append("updated_at = ?")
        values.append(float(now))
        values.append(task_id)
        with self.write_transaction():
            cur = self._conn.execute(f"UPDATE tasks SET {', '.join(fields)} WHERE task_id = ?", values)
            if cur.rowcount != 1:
                raise StoreError("task:not_found")
        return self.require_task(task_id)

    def mark_running(
        self, task_id: str, *, node_id: str, lease_id: str, lease_epoch: int,
        resume_from: int, now: float,
    ) -> TaskView:
        with self.write_transaction():
            row = self._conn.execute("SELECT attempts FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            if row is None:
                raise StoreError("task:not_found")
            self._conn.execute(
                "UPDATE tasks SET state = ?, attempts = ?, node_id = ?, lease_id = ?, lease_epoch = ?,"
                " reason = NULL, resume_from = ?, updated_at = ? WHERE task_id = ?",
                (TaskState.RUNNING.value, int(row[0]) + 1, node_id, lease_id, int(lease_epoch),
                 int(resume_from), float(now), task_id),
            )
            self._event_locked("task.started", task_id, node_id,
                               {"lease_id": lease_id, "epoch": int(lease_epoch), "resume_from": int(resume_from)}, now=now)
            return self.require_task(task_id)

    def finish_task(self, task_id: str, state: TaskState, *, reason: str | None = None, now: float) -> TaskView:
        if state not in {TaskState.DONE, TaskState.FAILED, TaskState.CANCELLED, TaskState.BLOCKED}:
            raise StoreError("state:not_terminal")
        with self.write_transaction():
            cur = self._conn.execute(
                "UPDATE tasks SET state = ?, reason = ?, lease_id = NULL, updated_at = ? WHERE task_id = ?",
                (state.value, reason, float(now), task_id),
            )
            if cur.rowcount != 1:
                raise StoreError("task:not_found")
            self._event_locked(f"task.{state.value}", task_id, None, {"reason": reason}, now=now)
            return self.require_task(task_id)

    def reset_to_pending(self, task_id: str, *, reason: str, now: float) -> TaskView:
        """Recovery: keep the checkpoint/attempt counter, clear the dead lease binding."""
        with self.write_transaction():
            cur = self._conn.execute(
                "UPDATE tasks SET state = ?, node_id = NULL, lease_id = NULL, reason = ?, updated_at = ?"
                " WHERE task_id = ? AND state = ?",
                (TaskState.PENDING.value, reason, float(now), task_id, TaskState.RUNNING.value),
            )
            if cur.rowcount:
                self._event_locked("task.recovered", task_id, None, {"reason": reason}, now=now)
            return self.require_task(task_id)

    # ---- checkpoints -----------------------------------------------------------
    def save_checkpoint(self, task_id: str, step: int, payload: dict[str, Any], *, now: float) -> int:
        """Persist a checkpoint and return the durable (possibly unchanged) step."""
        if type(step) is not int or step < 0:
            raise StoreError("checkpoint:invalid")
        text = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
        with self.write_transaction():
            current = self._conn.execute(
                "SELECT step FROM checkpoints WHERE task_id = ?", (task_id,)
            ).fetchone()
            if current is not None and int(step) < int(current[0]):
                # A fenced/stale worker must never move the durable cursor backwards.
                return int(current[0])
            self._conn.execute(
                "INSERT INTO checkpoints (task_id, step, payload, updated_at) VALUES (?, ?, ?, ?)"
                " ON CONFLICT(task_id) DO UPDATE SET step = excluded.step, payload = excluded.payload,"
                " updated_at = excluded.updated_at",
                (task_id, int(step), text, float(now)),
            )
            self._conn.execute(
                "UPDATE tasks SET resume_from = ?, updated_at = ? WHERE task_id = ?",
                (int(step), float(now), task_id),
            )
            self._event_locked("task.checkpoint", task_id, None, {"step": int(step)}, now=now)
            return int(step)

    def checkpoint_step(self, task_id: str) -> int:
        with self._lock:
            row = self._conn.execute("SELECT step FROM checkpoints WHERE task_id = ?", (task_id,)).fetchone()
        return 0 if row is None else int(row[0])

    def read_checkpoint(self, task_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT step, payload FROM checkpoints WHERE task_id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        return {"step": int(row[0]), "payload": json.loads(row[1])}

    # ---- leases ----------------------------------------------------------------
    @staticmethod
    def _lease(row: sqlite3.Row | tuple) -> Lease:
        (lease_id, task_id, node_id, epoch, issued_at, expires_at, ram_mb, state) = row
        return Lease(lease_id=lease_id, task_id=task_id, node_id=node_id, epoch=int(epoch),
                     issued_at=float(issued_at), expires_at=float(expires_at), ram_mb=int(ram_mb),
                     state=LeaseState(state))

    def next_epoch(self, task_id: str) -> int:
        with self._lock:
            lease_epoch = self._conn.execute(
                "SELECT COALESCE(MAX(epoch), 0) FROM leases WHERE task_id = ?", (task_id,)
            ).fetchone()[0]
            task_epoch = self._conn.execute(
                "SELECT lease_epoch FROM tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return max(int(lease_epoch), 0 if task_epoch is None else int(task_epoch[0])) + 1

    def insert_lease(self, lease: Lease) -> None:
        with self.write_transaction():
            try:
                self._conn.execute(
                    "INSERT INTO leases (lease_id, task_id, node_id, epoch, issued_at, expires_at, ram_mb, state)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (lease.lease_id, lease.task_id, lease.node_id, lease.epoch, lease.issued_at,
                     lease.expires_at, lease.ram_mb, lease.state.value),
                )
            except sqlite3.IntegrityError:
                raise StoreError("lease:exists") from None
            self._event_locked("lease.acquired", lease.task_id, lease.node_id,
                               {"lease_id": lease.lease_id, "epoch": lease.epoch}, now=lease.issued_at)

    def get_lease(self, lease_id: str) -> Lease | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT lease_id, task_id, node_id, epoch, issued_at, expires_at, ram_mb, state"
                " FROM leases WHERE lease_id = ?", (lease_id,)
            ).fetchone()
        return None if row is None else self._lease(row)

    def active_lease(self, task_id: str) -> Lease | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT lease_id, task_id, node_id, epoch, issued_at, expires_at, ram_mb, state"
                " FROM leases WHERE task_id = ? AND state = ? ORDER BY epoch DESC LIMIT 1",
                (task_id, LeaseState.ACTIVE.value),
            ).fetchone()
        return None if row is None else self._lease(row)

    def set_lease_state(self, lease_id: str, state: LeaseState, *, now: float) -> Lease:
        if state not in {LeaseState.RELEASED, LeaseState.EXPIRED, LeaseState.REVOKED}:
            raise StoreError("lease_state:invalid")
        with self.write_transaction():
            cur = self._conn.execute("UPDATE leases SET state = ? WHERE lease_id = ?", (state.value, lease_id))
            if cur.rowcount != 1:
                raise StoreError("lease:not_found")
            lease = self.get_lease(lease_id)
            if lease is None:  # pragma: no cover - row deleted concurrently
                raise StoreError("lease:not_found")
            self._event_locked(f"lease.{state.value}", lease.task_id, lease.node_id,
                               {"lease_id": lease_id, "epoch": lease.epoch}, now=now)
            return lease

    def renew_lease(self, lease_id: str, *, expires_at: float) -> Lease:
        with self.write_transaction():
            cur = self._conn.execute(
                "UPDATE leases SET expires_at = ? WHERE lease_id = ? AND state = ?",
                (float(expires_at), lease_id, LeaseState.ACTIVE.value),
            )
            if cur.rowcount != 1:
                raise StoreError("lease:inactive")
            lease = self.get_lease(lease_id)
            if lease is None:  # pragma: no cover
                raise StoreError("lease:not_found")
            return lease

    def expire_leases(self, *, now: float) -> list[Lease]:
        with self.write_transaction():
            rows = self._conn.execute(
                "SELECT lease_id, task_id, node_id, epoch, issued_at, expires_at, ram_mb, state"
                " FROM leases WHERE state = ? AND expires_at <= ? ORDER BY issued_at",
                (LeaseState.ACTIVE.value, float(now)),
            ).fetchall()
            expired = [self._lease(row) for row in rows]
            for lease in expired:
                self._conn.execute("UPDATE leases SET state = ? WHERE lease_id = ?",
                                   (LeaseState.EXPIRED.value, lease.lease_id))
                self._event_locked("lease.expired", lease.task_id, lease.node_id,
                                   {"lease_id": lease.lease_id, "epoch": lease.epoch}, now=now)
        return expired

    def active_leases(self) -> list[Lease]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT lease_id, task_id, node_id, epoch, issued_at, expires_at, ram_mb, state"
                " FROM leases WHERE state = ?", (LeaseState.ACTIVE.value,)
            ).fetchall()
        return [self._lease(row) for row in rows]

    # ---- durable exactly-once effects ------------------------------------------
    def claim_effect(self, task_id: str, step_id: str, *, now: float) -> bool:
        if not task_id or not step_id:
            raise StoreError("effect:invalid")
        with self.write_transaction():
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO effects (task_id, step_id, created_at) VALUES (?, ?, ?)",
                (task_id, step_id, float(now)),
            )
            return cur.rowcount == 1

    def effects(self, task_id: str) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT step_id FROM effects WHERE task_id = ? ORDER BY created_at, step_id", (task_id,)
            ).fetchall()
        return [row[0] for row in rows]

    # ---- worktree snapshot -----------------------------------------------------
    def put_worktree_file(self, task_id: str, rel_path: str, content: bytes, *, now: float) -> str:
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        with self.write_transaction():
            self._conn.execute(
                "INSERT INTO worktree_files (task_id, rel_path, content, sha256, updated_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(task_id, rel_path) DO UPDATE SET content = excluded.content,"
                " sha256 = excluded.sha256, updated_at = excluded.updated_at",
                (task_id, rel_path, content, digest, float(now)),
            )
        return digest

    def list_worktree_files(self, task_id: str) -> list[tuple[str, bytes, str]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT rel_path, content, sha256 FROM worktree_files WHERE task_id = ? ORDER BY rel_path",
                (task_id,),
            ).fetchall()
        return [(row[0], bytes(row[1]), row[2]) for row in rows]

    def get_worktree_file(self, task_id: str, rel_path: str) -> bytes | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT content FROM worktree_files WHERE task_id = ? AND rel_path = ?", (task_id, rel_path)
            ).fetchone()
        return None if row is None else bytes(row[0])

    def delete_worktree_files(self, task_id: str) -> int:
        with self.write_transaction():
            cur = self._conn.execute("DELETE FROM worktree_files WHERE task_id = ?", (task_id,))
            return cur.rowcount

    # ---- usage / events --------------------------------------------------------
    def add_usd(self, task_id: str, amount: float, *, now: float) -> float:
        if type(amount) not in (int, float) or isinstance(amount, bool) or amount < 0:
            raise StoreError("usd:invalid")
        with self.write_transaction():
            self._conn.execute(
                "INSERT INTO usage (task_id, usd) VALUES (?, ?) ON CONFLICT(task_id) DO UPDATE"
                " SET usd = usage.usd + excluded.usd", (task_id, float(amount)),
            )
            total = self._conn.execute("SELECT usd FROM usage WHERE task_id = ?", (task_id,)).fetchone()[0]
        return float(total)

    def task_usd(self, task_id: str) -> float:
        with self._lock:
            row = self._conn.execute("SELECT usd FROM usage WHERE task_id = ?", (task_id,)).fetchone()
        return 0.0 if row is None else float(row[0])

    def total_usd(self) -> float:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(SUM(usd), 0) FROM usage").fetchone()
        return float(row[0])

    def append_event(self, kind: str, *, task_id: str | None = None, node_id: str | None = None,
                     detail: dict[str, Any] | None = None, now: float) -> int:
        with self.write_transaction():
            return self._event_locked(kind, task_id, node_id, detail or {}, now=now)

    def _event_locked(self, kind: str, task_id: str | None, node_id: str | None,
                      detail: dict[str, Any], *, now: float | None = None) -> int:
        # Caller holds the lock and an open transaction; ``now`` is optional for schema-own events.
        stamp = 0.0 if now is None else float(now)
        cur = self._conn.execute(
            "INSERT INTO events (at, kind, task_id, node_id, detail) VALUES (?, ?, ?, ?, ?)",
            (stamp, kind, task_id, node_id, json.dumps(detail, sort_keys=True, ensure_ascii=False, default=str)),
        )
        return int(cur.lastrowid)

    def events(self, *, since_seq: int = 0, task_id: str | None = None, limit: int = 10_000) -> list[dict[str, Any]]:
        if type(since_seq) is not int or since_seq < 0:
            raise StoreError("cursor:invalid")
        query = "SELECT seq, at, kind, task_id, node_id, detail FROM events WHERE seq > ?"
        args: list[Any] = [since_seq]
        if task_id is not None:
            query += " AND task_id = ?"
            args.append(task_id)
        query += " ORDER BY seq LIMIT ?"
        args.append(int(limit))
        with self._lock:
            rows = self._conn.execute(query, args).fetchall()
        return [
            {"seq": int(row[0]), "at": float(row[1]), "kind": row[2], "task_id": row[3],
             "node_id": row[4], "detail": json.loads(row[5])}
            for row in rows
        ]

    def last_event_seq(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(seq), 0) FROM events").fetchone()
        return int(row[0])
