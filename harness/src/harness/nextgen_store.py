"""SQLite intent, lease, lineage, recovery and outbox for NextGenSqX.

The database is private to one owner-bound fixture/experiment. Every worker
mutation is fenced by attempt *and* run identity/epoch/task revision. There is
no implicit stop recovery and no success transition based solely on exit code.
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import asdict, dataclass, is_dataclass
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable, Mapping

from .nextgen_policy import NextGenPolicy, PolicyError, PinnedStateDirectory, RootBinding
from .nextgen_work import (
    SCHEMA_VERSION, AttemptLease, AttemptRecord, AttemptStatus, ExecutionResult,
    OutboxDelivery, Phase, ProcessEvidence, ProcessIdentity, ReviewTransmission, ReviewVerdict, RunLease,
    RunStatus, TaskRecord, TaskStatus, TERMINAL_TASK_STATES, WaitKind, WorkError,
    WorkIntent, canonical_json, digest_json, evidence_tail_digest, load_json_object, reject_budget_aliases,
)


class StoreError(WorkError):
    """Stable storage or concurrency error; details are not secret-bearing."""


@dataclass(frozen=True)
class Claim:
    lease: AttemptLease
    task: TaskRecord
    attempt: AttemptRecord


@dataclass(frozen=True)
class ProgramSnapshot:
    program_id: str
    status: str
    config_digest: str
    policy_digest: str
    base_sha: str
    fixture: bool
    control_command_id: str | None
    active_run: RunLease | None
    events: int


_SQL = """
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS component_processes (
    attempt_id TEXT NOT NULL, identity_json TEXT NOT NULL,
    component TEXT NOT NULL, correlation_id TEXT NOT NULL,
    observed_wall_seconds REAL NOT NULL,
    PRIMARY KEY(attempt_id, identity_json));
CREATE TABLE IF NOT EXISTS programs (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), program_id TEXT NOT NULL UNIQUE,
    binding_json TEXT NOT NULL, policy_json TEXT NOT NULL, config_digest TEXT NOT NULL,
    base_sha TEXT NOT NULL, status TEXT NOT NULL, control_command_id TEXT,
    control_action TEXT, revision INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS intake (
    task_id TEXT PRIMARY KEY, program_id TEXT NOT NULL, intent_digest TEXT NOT NULL UNIQUE,
    stable_task_key TEXT NOT NULL UNIQUE, intent_json TEXT NOT NULL, accepted INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS tasks (
    task_id TEXT PRIMARY KEY, program_id TEXT NOT NULL, priority INTEGER NOT NULL,
    payload_hash TEXT NOT NULL, status TEXT NOT NULL, attempts INTEGER NOT NULL,
    not_before_wall_seconds REAL NOT NULL, revision INTEGER NOT NULL,
    updated_wall_seconds REAL NOT NULL,
    active_attempt_id TEXT, lease_epoch INTEGER NOT NULL DEFAULT 0,
    run_id TEXT, run_epoch INTEGER, wait_kind TEXT NOT NULL DEFAULT 'none',
    reason TEXT, repeated_fingerprint TEXT, repeated_count INTEGER NOT NULL DEFAULT 0,
    candidate_digest TEXT);
CREATE TABLE IF NOT EXISTS owners (
    owner_id TEXT PRIMARY KEY, status TEXT NOT NULL, command_id TEXT, command_action TEXT);
CREATE TABLE IF NOT EXISTS runs (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1), epoch INTEGER NOT NULL,
    lease_counter INTEGER NOT NULL DEFAULT 0,
    run_id TEXT, owner_json TEXT, expires REAL NOT NULL, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS attempts (
    attempt_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, number INTEGER NOT NULL,
    active INTEGER NOT NULL, lease_epoch INTEGER NOT NULL, run_id TEXT NOT NULL,
    run_epoch INTEGER NOT NULL, task_fingerprint TEXT NOT NULL, status TEXT NOT NULL,
    claim_json TEXT NOT NULL, before_json TEXT, steps_used INTEGER NOT NULL DEFAULT 0,
    pending_json TEXT,
    cycles_used INTEGER NOT NULL DEFAULT 0,
    ended_wall_seconds REAL, result_json TEXT, review_json TEXT,
    phase TEXT NOT NULL DEFAULT 'lease', steps_in_review INTEGER NOT NULL DEFAULT 0,
    worker_json TEXT,
    resume_count INTEGER NOT NULL DEFAULT 0,
    committed_wall_seconds REAL NOT NULL DEFAULT 0,
    UNIQUE(task_id, number));
CREATE UNIQUE INDEX IF NOT EXISTS one_active_attempt_per_task ON attempts(task_id) WHERE active=1;
CREATE TABLE IF NOT EXISTS events (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT, program_id TEXT NOT NULL,
    epoch INTEGER NOT NULL, task_id TEXT, attempt_id TEXT, kind TEXT NOT NULL,
    payload_json TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (
    delivery_id TEXT PRIMARY KEY, idempotency_key TEXT NOT NULL UNIQUE,
    task_id TEXT NOT NULL, attempt_id TEXT NOT NULL, kind TEXT NOT NULL,
    payload_json TEXT NOT NULL, payload_digest TEXT NOT NULL, status TEXT NOT NULL,
    send_attempts INTEGER NOT NULL, not_before_wall_seconds REAL NOT NULL, reason TEXT);
"""
_MAX_SECONDS = 10_000_000.0
_DEADLINE_EXPIRED_REASON = "generation_deadline_expired"
_GENERATION_RESULT_FIELDS = frozenset({
    "format", "request_id", "status", "reason", "budget", "artifact_path",
    "candidate_sha", "builder_provider_identity", "builder_model_identity",
    "diagnostic_path", "execution_result_path",
})


def dump(record) -> str:
    if record is None or isinstance(record, Mapping):
        return canonical_json(record)
    return canonical_json(record.to_dict() if hasattr(record, "to_dict") else asdict(record))


def identity_alive(identity: ProcessIdentity) -> bool:
    """Verify stable process start identity; supply another port in deterministic tests."""
    return _process_alive(identity)


def _process_alive(identity: ProcessIdentity) -> bool:
    if not isinstance(identity, ProcessIdentity) or identity.pid <= 0:
        return False
    try:
        with open(f"/proc/{identity.pid}/stat", "rb") as stream:
            raw = stream.read(8192)
        _prefix, _name, tail = raw.rpartition(b")")
        parts = tail.split()
        return len(parts) >= 20 and parts[0] != b"Z" and parts[19].decode("ascii") == identity.start_identity
    except (OSError, UnicodeDecodeError):
        return False


def new_run_id() -> str:
    return "run-" + secrets.token_hex(16)


def _outbox_row(row):
    if row["idempotency_key"] != "nextgen:" + row["delivery_id"]:
        raise StoreError("outbox:idempotency_key")
    return OutboxDelivery(**{key: row[key] for key in OutboxDelivery.__dataclass_fields__ if key != "payload" and not key.isupper()},
                          payload=load_json_object(row["payload_json"]))


def find_generation_result(execution, root):
    """Reopen only the known-relative private result, without trusting its path."""
    from .nextgen_program_store import read_composition_file
    path = Path(execution.result_path)
    try:
        relative = path.relative_to(root)
    except ValueError as exc:
        raise StoreError("program:private_result_required") from exc
    if not path.is_absolute() or path != root / relative:
        raise StoreError("program:private_result_required")
    try:
        raw, _digest, _info = read_composition_file(root, relative)
        if raw.rstrip(b"\n") != path.read_bytes().rstrip(b"\n"):
            raise StoreError("program:result_changed_while_reading")
        result = load_json_object(raw)
    except (OSError, ValueError, TypeError, WorkError) as exc:
        if isinstance(exc, StoreError):
            raise
        raise StoreError("program:private_result_required") from exc
    canonical_bytes = canonical_json(result).encode("utf-8")
    if raw.rstrip(b"\n") != canonical_bytes:
        raise StoreError("program:result_digest")
    if hashlib.sha256(raw.rstrip(b"\n")).hexdigest() != execution.result_sha256:
        raise StoreError("program:result_digest")
    if result.get("format") == "nextgen.execution-result.v1" and result.get("execution_result_path") != str(path):
        raise StoreError("program:result_identity")
    return result


def read_result_digest(read):
    """Bind detached artifact body/tail without inventing parent file hashes."""
    return digest_json({"candidate": read.candidate.candidate_sha, "input_sha256": read.input_sha256,
                        "body_sha256": read.body_sha256, "tail_sha256": read.tail_sha256})


class NextGenStore:
    """Small stdlib store, one private DB, no config or provider access.

    ``clock`` is Unix time; ``monotonic`` is only for waits. ``pid_alive`` must
    verify the caller's recorded pid *and start identity*. A false result
    requires recovery/fencing, never success of the affected work.
    """
    def __init__(self, directory: str | Path, *, clock: Callable[[], float] | None = None,
                 monotonic: Callable[[], float] | None = None,
                 pid_alive: Callable[[ProcessIdentity], bool] | None = None,
                 readonly: bool = False):
        if type(readonly) is not bool:
            raise TypeError("store:readonly_requires_bool")
        self._readonly = readonly
        self.directory = Path(directory)
        self.clock = time.time if clock is None else clock
        self.monotonic = time.monotonic if monotonic is None else monotonic
        self.pid_alive = _process_alive if pid_alive is None else pid_alive
        self._lock = threading.RLock()
        self._changed = threading.Condition(self._lock)
        self._closed = False
        self._closing = False
        try:
            self._root = PinnedStateDirectory(self.directory, readonly=readonly)
            if readonly:
                self._ensure_read_only()
            else:
                self._ensure()
        except StoreError:
            self._root.close()
            self._closed = True
            raise
        except (PolicyError, OSError) as exc:
            if hasattr(self, "_root"):
                self._root.close()
            self._closed = True
            raise StoreError("store:private_path_required") from exc

    def status(self):
        try:
            snapshot = self.snapshot()
        except StoreError as exc:
            if str(exc) == "store:unknown_program":
                return {"initialized": False, "status": "uninitialized"}
            raise
        tasks = self.tasks()
        policy = self.introspect()["policy"]
        now = self.clock()
        pending_review = sum(1 for task in tasks
                             if task.status is TaskStatus.REVIEW_WAIT
                             and task.active_attempt_id is not None
                             and task.wait_kind is WaitKind.REVIEW)
        capacity = {
            "max_pending_candidates": policy.max_pending_candidates,
            "pending_review_candidates": pending_review,
            "new_candidate_admitted": policy.admits_candidate(pending_review),
            "queued": sum(1 for task in tasks if task.status is TaskStatus.QUEUED),
            "retry_wait": sum(1 for task in tasks if task.status is TaskStatus.RETRY_WAIT),
            "backoff_waiting": sum(1 for task in tasks
                                   if task.status is TaskStatus.RETRY_WAIT
                                   and now < task.not_before_wall_seconds),
        }
        return {"initialized": True, "program": asdict(snapshot),
                "tasks": [task.to_dict() for task in tasks],
                "pending_outbox": len(self.outbox()), "integrated": False,
                "capacity": capacity}

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, traceback):
        if not self._closed:
            self.close()
        return False

    def _connection(self) -> sqlite3.Connection:
        if self._closed:
            raise StoreError("store:closed")
        try:
            return self._root.connect()
        except (PolicyError, OSError, sqlite3.Error) as exc:
            raise StoreError("store:private_path_required") from exc

    def _close_connection(self, conn):
        try:
            self._root.close_connection(conn)
        except (PolicyError, OSError, sqlite3.Error) as exc:
            raise StoreError("store:private_path_required") from exc

    def _ensure(self) -> None:
        conn = self._connection()
        try:
            conn.executescript(_SQL)
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, SCHEMA_VERSION):
                raise StoreError("store:schema_version")
            conn.execute("PRAGMA user_version=" + str(SCHEMA_VERSION))
            conn.execute("INSERT OR IGNORE INTO runs(singleton,epoch,run_id,owner_json,expires,status) VALUES(1,0,NULL,NULL,0,'empty')")
            database_info = self._root.stat("state.sqlite3")
            if database_info.st_uid != os.getuid():
                raise StoreError("store:owner")
            os.chmod("state.sqlite3", 0o600, dir_fd=self._root._fd, follow_symlinks=False)
            self._root.verify_database(conn)
            self._root.verify_database(conn)
        except (PolicyError, OSError) as exc:
            raise StoreError("store:private_path_required") from exc
        finally:
            self._close_connection(conn)

    def _ensure_read_only(self) -> None:
        """Verify existing durable state without initialization or journal changes."""
        conn = self._connection()
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version != SCHEMA_VERSION:
                raise StoreError("store:schema_version")
            self._root.verify_database(conn)
        finally:
            self._close_connection(conn)

    def _execute(self, func, *, write=False):
        if write and self._readonly:
            raise StoreError("store:read_only")
        with self._lock:
            conn = self._connection()
            try:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                        raise StoreError("store:integrity_check")
                    tracked = conn.execute("SELECT run_id,epoch FROM runs WHERE singleton=1").fetchone()
                    expired_run = (tracked["run_id"], tracked["epoch"]) if tracked else None
                value = func(conn)
                if write:
                    self._commit_fence(conn)
                    conn.execute("COMMIT")
                    self._changed.notify_all()
                return value
            except WorkError as exc:
                rollback = conn.in_transaction
                if rollback:
                    conn.execute("ROLLBACK")
                if str(exc) == "run:lease_expired" and rollback:
                    # A late commit cannot carry its fence in the same atomic
                    # transaction; first undo all candidate changes, then CAS
                    # exactly this expired run in a fresh tiny transaction.
                    self._commit_expired_fence(expired_run)
                # Known resource refusal is translated only at the explicit
                # admission boundary; arbitrary low-level errors are unchanged.
                if str(exc) == "program:review_admission_fenced":
                    raise StoreError(str(exc)) from exc
                if isinstance(exc, StoreError):
                    raise
                raise StoreError("store:untrusted_data") from exc
            except (sqlite3.Error, OSError, ValueError, TypeError, KeyError, OverflowError) as exc:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise StoreError("store:write_failed" if write else "store:untrusted_data") from exc
            finally:
                self._close_connection(conn)

    def _commit_fence(self, conn):
        """Enforce the recorded wall deadline immediately before every commit."""
        row = conn.execute("SELECT run_id,epoch,expires FROM runs WHERE singleton=1").fetchone()
        if row is None or row["run_id"] is None or self._bounded(row["expires"], 0) == 0 or self.clock() < row["expires"]:
            return
        raise StoreError("run:lease_expired")

    def _commit_expired_fence(self, expected):
        """Atomically fence only the expired generation seen by the rolled-back write."""
        conn = self._connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT run_id,epoch,expires FROM runs WHERE singleton=1").fetchone()
            expected_run, expected_epoch = expected
            if row is not None and (row["run_id"], row["epoch"]) == expected and row["expires"] > 0 and self.clock() >= row["expires"]:
                conn.execute("UPDATE runs SET status='fenced',expires=0 WHERE singleton=1 AND run_id=? AND epoch=?",
                             (expected_run, expected_epoch))
                for task in [self.task_from_row(conn, raw) for raw in conn.execute(
                    "SELECT * FROM tasks WHERE active_attempt_id IS NOT NULL").fetchall()]:
                    self._interrupt_attempt(conn, task, "run:lease_expired")
                conn.execute("COMMIT")
                self._changed.notify_all()
            else:
                conn.execute("ROLLBACK")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            self._close_connection(conn)

    @staticmethod
    def _strict_object(raw) -> dict:
        data = load_json_object(raw)
        reject_budget_aliases(data)
        return data

    def _program(self, conn) -> sqlite3.Row:
        rows = conn.execute("SELECT * FROM programs").fetchall()
        if len(rows) != 1:
            raise StoreError("store:unknown_program")
        return rows[0]

    @staticmethod
    def _binding(row) -> RootBinding:
        return RootBinding.from_dict(load_json_object(row["binding_json"]))

    def introspect(self) -> dict:
        def read(conn):
            row = self._program(conn)
            runs = conn.execute("SELECT * FROM runs").fetchall()
            if len(runs) != 1:
                raise StoreError("store:run_registry")
            binding = self._binding(row)
            policy = NextGenPolicy.from_dict(load_json_object(row["policy_json"]))
            if policy.grant.program_id != row["program_id"] or binding.program_id != row["program_id"]:
                raise StoreError("store:program_binding")
            return {"binding": binding, "policy": policy, **dict(row),
                    "run": dict(runs[0])}
        return self._execute(read)

    def initialize(self, binding: RootBinding, policy: NextGenPolicy,
                   intents: Iterable[WorkIntent], config_digest: str) -> bool:
        """Atomically persist accepted intake before any executor is invoked."""
        entries = sorted(intents, key=lambda item: (item.stable_task_key, item.task_id,
                                                    canonical_json(item.to_dict())))
        if not entries or len(entries) > 10000:
            raise StoreError("intake:empty_or_too_large")
        for intent in entries:
            policy.validate_intent(intent)
            if (intent.program_id != binding.program_id or intent.fixture != binding.fixture
                    or intent.branch != binding.branch or intent.parent_base_sha != binding.base_sha
                    or intent.worktree != "."):
                raise StoreError("intake:root_binding")
        digest = canonical_json({
            "binding": binding.to_dict(), "policy": policy.to_dict(),
            "intents": [intent.to_dict() for intent in entries], "config_digest": config_digest,
        })
        def initialize_tx(conn):
            existing = conn.execute("SELECT * FROM programs").fetchall()
            if existing:
                if len(existing) != 1:
                    raise StoreError("store:programs")
                row = existing[0]
                actual = canonical_json({
                    "binding": load_json_object(row["binding_json"]),
                    "policy": load_json_object(row["policy_json"]),
                    "intents": [load_json_object(r[0]) for r in conn.execute(
                        "SELECT intent_json FROM intake WHERE program_id=? ORDER BY stable_task_key,task_id,intent_json", (row["program_id"],))],
                    "config_digest": row["config_digest"],
                })
                # SQLite collation is not byte identity; exact digest is authoritative.
                if digest != actual:
                    raise StoreError("intake:immutable_binding_mismatch")
                return False
            if not isinstance(config_digest, str) or not config_digest.startswith("sha256:"):
                raise StoreError("intake:config_digest")
            conn.execute("INSERT INTO programs VALUES(1,?,?,?, ?,?,'active',NULL,NULL,1)", (
                binding.program_id, dump(binding), dump(policy), config_digest, binding.base_sha))
            for intent in entries:
                if not intent.accepted_intent:
                    raise StoreError("intake:not_accepted")
                conn.execute("INSERT INTO intake VALUES(?,?,?,?,?,1)", (
                    intent.task_id, intent.program_id, intent.intent_digest,
                    intent.stable_task_key, dump(intent)))
                self._new_task(conn, intent)
            self._event(conn, None, "intake.accepted", {"count": len(entries), "config_digest": config_digest})
            return True
        return self._execute(initialize_tx, write=True)

    def _new_task(self, conn, intent: WorkIntent) -> None:
        now = self.clock()
        conn.execute("INSERT INTO tasks (task_id,program_id,priority,payload_hash,status,attempts,not_before_wall_seconds,updated_wall_seconds,revision) " \
                    "VALUES(?,?,?,?,'queued',0,0,?,1)", (
            intent.task_id, intent.program_id, intent.priority, intent.intent_digest, now))
        conn.execute("INSERT INTO owners VALUES(?,'active',NULL,NULL) ON CONFLICT(owner_id) DO NOTHING", (intent.owner_id,))

    def task_from_row(self, conn, row) -> TaskRecord:
        intake = conn.execute("SELECT intent_json FROM intake WHERE task_id=?", (row["task_id"],)).fetchone()
        if intake is None:
            raise StoreError("store:missing_intent")
        intent = WorkIntent.from_dict(self._strict_object(intake[0]))
        if intent.task_id != row["task_id"]:
            raise StoreError("store:task_lineage")
        record = TaskRecord.from_row({**dict(row), "intent_json": intake[0]})
        if record.intent != intent or record.intent.task_id != row["task_id"]:
            raise StoreError("store:task_tamper")
        if row["payload_hash"] != intent.intent_digest:
            raise StoreError("store:task_index")
        if self._paused(conn, intent.owner_id) and record.status in (TaskStatus.QUEUED, TaskStatus.RETRY_WAIT, TaskStatus.RUNNING):
            raise StoreError("store:unpaused_under_owner_pause")
        return record

    def attempt_from_row(self, row) -> AttemptRecord:
        values = dict(row)
        values.update(load_json_object(row["claim_json"]))
        for field_name in ("status", "ended_wall_seconds", "result_json", "review_json", "phase", "worker_json"):
            values[field_name] = row[field_name]
        record = AttemptRecord.from_row(values)
        if ((record.lease_epoch != row["lease_epoch"] or record.run_id != row["run_id"]
                or record.run_epoch != row["run_epoch"] or (row["active"] != (record.status in {
                    AttemptStatus.PREPARED, AttemptStatus.IMPLEMENTING, AttemptStatus.VERIFYING,
                    AttemptStatus.WHOLE_BODY_REVIEW, AttemptStatus.TAIL_REREVIEW, AttemptStatus.RETRY_WAIT,
                })) or record.task_id != row["task_id"])):
            raise StoreError("store:attempt_binding")
        if record.task_revision < 1:
            raise StoreError("store:attempt_revision")
        return record

    def _paused(self, conn, owner_id: str) -> bool:
        row = conn.execute("SELECT status FROM owners WHERE owner_id=?", (owner_id,)).fetchone()
        if row is None:
            raise StoreError("store:unknown_owner")
        return row[0] == "paused"

    def _task_hash(self, task_id: str) -> str:
        import hashlib
        return hashlib.sha256(task_id.encode()).hexdigest()

    def _event(self, conn, task_id, kind: str, payload=None, *, attempt_id=None) -> None:
        row = self._program(conn)
        run = conn.execute("SELECT epoch FROM runs WHERE singleton=1").fetchone()[0]
        body = {} if payload is None else dict(payload)
        canonical_json(body)
        conn.execute("INSERT INTO events(program_id,epoch,task_id,attempt_id,kind,payload_json) VALUES(?,?,?,?,?,?)", (
            row["program_id"], run, task_id, attempt_id, kind, canonical_json(body)))

    def snapshot(self) -> ProgramSnapshot:
        data = self.introspect()
        registry = data["run"]
        run = RunLease(registry["run_id"], registry["epoch"],
                       ProcessIdentity.from_dict(load_json_object(registry["owner_json"])),
                       registry["expires"]) if registry["status"] == "active" else None
        return ProgramSnapshot(data["program_id"], data["status"], data["config_digest"],
                               data["policy"].digest, data["base_sha"], data["binding"].fixture,
                               data["control_command_id"], run, self.event_position())

    def tasks(self) -> list[TaskRecord]:
        return self._execute(lambda c: [self.task_from_row(c, row) for row in c.execute(
            "SELECT * FROM tasks ORDER BY task_id")])

    def task(self, task_id: str) -> TaskRecord:
        return self._execute(lambda c: self._typed_task(c, task_id))

    def _typed_task(self, conn, task_id):
        row = conn.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
        if row is None:
            raise StoreError("task:not_found")
        return self.task_from_row(conn, row)

    def attempts(self, task_id: str | None = None) -> list[AttemptRecord]:
        return self._execute(lambda c: [self.attempt_from_row(row) for row in c.execute(
            "SELECT * FROM attempts WHERE (? IS NULL OR task_id=?) ORDER BY number", (task_id, task_id))])

    def outbox(self, *, pending_only=True) -> list[OutboxDelivery]:
        def read(conn):
            rows = conn.execute("SELECT * FROM outbox WHERE (?=0 OR status NOT IN ('sent','dead_letter')) ORDER BY delivery_id", (pending_only,))
            return [_outbox_row(row) for row in rows]
        return self._execute(read)

    def _require_program(self, conn, program_id: str, status="active") -> dict:
        program = self._program(conn)
        if program["program_id"] != program_id:
            raise StoreError("program:mismatch")
        if status is not None and program["status"] != status:
            raise StoreError("program:" + program["status"])
        return program

    def cleanup_targets(self):
        """Return durable identities only; presence here is never proof of exit."""
        def targets(conn):
            registry = conn.execute("SELECT owner_json FROM runs WHERE singleton=1").fetchone()
            if registry is None:
                raise StoreError("run:registry")
            owner = (ProcessIdentity.from_dict(self._strict_object(registry[0]))
                     if registry[0] is not None else None)
            workers = []
            seen = set()
            for row in conn.execute("SELECT worker_json FROM attempts WHERE worker_json IS NOT NULL ORDER BY attempt_id"):
                worker = ProcessIdentity.from_dict(self._strict_object(row[0]))
                if worker not in seen:
                    seen.add(worker)
                    workers.append(worker)
            for row in conn.execute("SELECT identity_json FROM component_processes ORDER BY attempt_id,rowid"):
                worker = ProcessIdentity.from_dict(self._strict_object(row[0]))
                if worker not in seen:
                    seen.add(worker)
                    workers.append(worker)
            return {"owner": owner, "workers": workers}
        return self._execute(targets)

    def record_cleanup(self, run_id, epoch, *, confirmed):
        """Persist a generation's proof; UNKNOWN can never be upgraded silently."""
        if (not isinstance(run_id, str) or not run_id or len(run_id) > 256
                or type(epoch) is not int or epoch < 0 or type(confirmed) is not bool):
            raise StoreError("run:cleanup_identity")
        key = "cleanup:" + run_id + ":" + str(epoch)
        def record(conn):
            disposition = "confirmed" if confirmed else "unknown"
            row = conn.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
            if row is not None:
                previous = self._strict_object(row[0])
                if set(previous) != {"disposition"} or previous["disposition"] not in ("confirmed", "unknown"):
                    raise StoreError("run:cleanup_disposition")
                if previous["disposition"] == "unknown":
                    disposition = "unknown"
            conn.execute("INSERT INTO metadata(key,value) VALUES(?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, canonical_json({"disposition": disposition})))
            return disposition
        return self._execute(record, write=True)

    def registry(self, run: RunLease, status: RunStatus) -> None:
        if not isinstance(run, RunLease) or not isinstance(status, RunStatus):
            raise StoreError("run:invalid_status")
        def write(conn):
            row = conn.execute("SELECT * FROM runs WHERE singleton=1").fetchone()
            owner = ProcessIdentity.from_dict(self._strict_object(row["owner_json"])) if row["owner_json"] else None
            if (row["run_id"], owner) != (run.run_id, run.owner):
                raise StoreError("run:registry_mismatch")
            # Repeated release/stop of this same run is idempotent. It never
            # writes with another run's epoch or revives a stopped program.
            if row["status"] != "active":
                if status in (RunStatus.RELEASED, RunStatus.STOP_ALREADY_ACTIVE):
                    return
                raise StoreError("run:registry_mismatch")
            if row["epoch"] != run.epoch or not self.pid_alive(run.owner):
                raise StoreError("run:registry_mismatch")
            if status is RunStatus.ACTIVE:
                return
            conn.execute("UPDATE runs SET status='stopped',expires=0 WHERE singleton=1")
            if status is RunStatus.STOP_ALREADY_ACTIVE:
                self._program_control(conn, self._program(conn), "stop", "run-stop")
        self._execute(write, write=True)

    def acquire_run(self, run_id: str, owner: ProcessIdentity, *, resume: bool=False,
                    lease_seconds: float=3600, command_id: str | None=None) -> RunLease:
        if not isinstance(owner, ProcessIdentity) or owner.pid != os.getpid() or not 1 <= lease_seconds <= 86400:
            raise StoreError("run:invalid_owner")
        if not resume:
            try:
                with open(f"/proc/{owner.pid}/stat", encoding="ascii") as stream:
                    identity = stream.read().split()
                if len(identity) < 22 or str(identity[21]) != owner.start_identity or identity[2] == "Z":
                    raise StoreError("run:start_identity")
            except (OSError, IndexError) as exc:
                raise StoreError("run:start_identity") from exc
        if self.introspect()["status"] == "stopped" and not resume:
            raise StoreError("run:stopped")
        def acquire(conn):
            prior = conn.execute("SELECT * FROM runs").fetchall()
            if len(prior) != 1:
                raise StoreError("run:registry")
            row = prior[0]
            epoch = self._bounded(row["epoch"], 0) + 1
            if row["status"] == "active":
                previous_owner = ProcessIdentity.from_dict(self._strict_object(row["owner_json"]))
                prior_expiry = self._bounded(row["expires"], 0)
                if row["run_id"] == run_id and previous_owner == owner and self.pid_alive(previous_owner):
                    return RunLease(run_id, row["epoch"], owner, prior_expiry)
                if self.pid_alive(previous_owner) and self.clock() < prior_expiry:
                    raise StoreError("run:already_active")
                # Owner no longer has write authority. Its worker results are stale.
            expires = self.clock() + min(lease_seconds, 86400)
            conn.execute("UPDATE runs SET epoch=?,run_id=?,owner_json=?,expires=?,status='active' WHERE singleton=1", (
                epoch, run_id, dump(owner), expires))
            # Reviewed candidates keep their exact result/digest through a dead run.
            for task_row in conn.execute("SELECT * FROM tasks WHERE active_attempt_id IS NOT NULL").fetchall():
                self._interrupt_attempt(conn, self.task_from_row(conn, task_row), "recovery.interrupted")
            for task_row in conn.execute("SELECT * FROM tasks").fetchall():
                task = self.task_from_row(conn, task_row)
                if self._paused(conn, task.intent.owner_id):
                    conn.execute("UPDATE tasks SET status='paused',reason='owner.paused',wait_kind='none',not_before_wall_seconds=0 WHERE task_id=? AND status IN ('queued','retry_wait','running','recovery')", (task.task_id,))
                conn.execute("UPDATE tasks SET run_id=NULL,run_epoch=NULL WHERE task_id=?", (task.task_id,))
            if self._program(conn)["status"] == "stopped":
                # This acquisition already revoked authority and interrupted its
                # attempts. Recovery must not advance the generation twice.
                self._program_control(conn, self._program(conn), "recover", command_id, run_update=False)
            self._event(conn, None, "run.acquired", {"run_epoch": epoch, "run_id": run_id})
            return RunLease(run_id, epoch, owner, expires)
        result = self._execute(acquire, write=True)
        for task in self.tasks():
            if task.active_attempt_id is not None and task.status is not TaskStatus.REVIEW_WAIT:
                raise StoreError("run:recovery_incomplete")
        return result

    def _bounded(self, value, minimum=0):
        if type(value) not in (int, float) or value < minimum or value > 10**12:
            raise StoreError("store:untrusted_number")
        return value

    def renew_run(self, run: RunLease, seconds=3600):
        duration = seconds
        def renew(conn):
            self.fence_run(conn, run)
            try:
                duration_value = float(duration)
                if duration_value <= 0 or duration_value > 86400:
                    raise ValueError
            except (TypeError, ValueError, OverflowError) as exc:
                raise StoreError("run:lease_seconds") from exc
            expires = self.clock() + duration_value
            conn.execute("UPDATE runs SET expires=? WHERE singleton=1", (expires,))
            row = conn.execute("SELECT * FROM runs WHERE singleton=1").fetchone()
            return RunLease(run.run_id, row["epoch"], run.owner, expires)
        return self._execute(renew, write=True)

    def _release_run(self, run):
        def release(conn):
            self.fence_run(conn, run)
            conn.execute("UPDATE runs SET status='stopped',expires=0 WHERE singleton=1")
            for task_row in conn.execute("SELECT * FROM tasks WHERE active_attempt_id IS NOT NULL").fetchall():
                self._interrupt_attempt(conn, self.task_from_row(conn, task_row), "recovery.run_released")
        self._execute(release, write=True)

    def fence_run(self, conn, run: RunLease):
        if conn is None:
            return self._execute(lambda c: self.fence_run(c, run))
        row = conn.execute("SELECT * FROM runs WHERE singleton=1").fetchone()
        if row is None or row["status"] != "active" or row["run_id"] != run.run_id \
                or row["epoch"] != run.epoch or row["owner_json"] != dump(run.owner):
            raise StoreError("run:stale_or_not_owned")
        if not self.pid_alive(run.owner):
            self._fence_uncertain_run(conn)
            raise StoreError("run:process_uncertain")
        self._program(conn)
        if self.clock() >= run.expires_wall_seconds:
            raise StoreError("run:lease_expired")
        return True

    def _fence_uncertain_run(self, conn):
        conn.execute("UPDATE runs SET status='uncertain',expires=0 WHERE singleton=1")
        for task_row in conn.execute("SELECT * FROM tasks WHERE active_attempt_id IS NOT NULL").fetchall():
            self._interrupt_attempt(conn, self.task_from_row(conn, task_row), "recovery.process_uncertain")

    def claim(self, run: RunLease) -> Claim | None:
        """Admit pending review or fence an interrupted claim before new work."""
        def pending(conn):
            self.fence_run(conn, run)
            program = self._program(conn)
            if program["status"] != "active":
                raise StoreError("run:program_not_active")
            rows = conn.execute("SELECT * FROM tasks WHERE active_attempt_id IS NOT NULL ORDER BY task_id").fetchall()
            policy = self.introspect()["policy"]
            leaked = [row["task_id"] for row in rows
                      if row["status"] not in ("running", "recovery", "review_wait", "paused")]
            if leaked:
                for task_id in leaked:
                    conn.execute("UPDATE tasks SET status='blocked',reason='store:orphaned_transfer' WHERE task_id=?", (task_id,))
                raise StoreError("store:orphaned_transfer")
            for row in rows:
                task = self.task_from_row(conn, row)
                attempt = self._typed_attempt(conn, task.active_attempt_id)
                candidate = (self._candidate_pending(conn, task, attempt)
                             if task.status is TaskStatus.REVIEW_WAIT and attempt.result_json is None else None)
                if task.status is TaskStatus.RUNNING and attempt.result_json is None:
                    if self.pid_alive(attempt.owner) and self._remaining(conn, task):
                        return None
                    self._interrupt_attempt(conn, task, "recovery.interrupted")
                    continue
                if attempt.result_json is None and candidate is None and task.status is not TaskStatus.PAUSED:
                    raise StoreError("attempt:invalid_active_attempt")
                if row["status"] not in ("review_wait", "paused"):
                    raise StoreError("attempt:phase_requires_result")
                resume_count = self._bounded(conn.execute("SELECT resume_count FROM attempts WHERE attempt_id=?", (attempt.attempt_id,)).fetchone()[0])
                if not self._remaining(conn, task) or resume_count > task.intent.retry.max_attempts * 2 + 1:
                    conn.execute("UPDATE attempts SET active=0,status='blocked' WHERE attempt_id=?", (attempt.attempt_id,))
                    self._block_without_process(conn, run, task, "attempt.budget_exhausted")
                    continue
                if task.status is TaskStatus.REVIEW_WAIT:
                    conn.execute("UPDATE attempts SET claim_json=json_set(claim_json,'$.task_revision',?) WHERE attempt_id=?",
                                 (task.revision, attempt.attempt_id))
                    conn.execute("UPDATE tasks SET run_id=?,run_epoch=?,status='review_wait',wait_kind='review' WHERE task_id=?",
                                 (run.run_id, run.epoch, task.task_id))
                    return Claim(AttemptLease(task.task_id, attempt.attempt_id, task.lease_epoch,
                        run.run_id, run.epoch, task.revision), self._typed_task(conn, task.task_id),
                        self._typed_attempt(conn, attempt.attempt_id))
                self._interrupt_attempt(conn, task, "recovery.interrupted")
            return None
        restored = self._execute(pending, write=True)
        return restored if restored is not None else self._claim_new(run)

    def _claim_new(self, run: RunLease) -> Claim | None:
        def select(conn):
            self.fence_run(conn, run)
            program = self._program(conn)
            if program["status"] != "active" or self.clock() >= run.expires_wall_seconds:
                raise StoreError("run:lease_expired")
            pending = conn.execute("SELECT task_id FROM tasks WHERE status='review_wait' AND active_attempt_id IS NOT NULL AND wait_kind='review'").fetchall()
            policy = self.introspect()["policy"]
            candidates = conn.execute(
                "SELECT * FROM tasks WHERE status IN ('queued','retry_wait') ORDER BY priority DESC,rowid ASC").fetchall()
            eligible = []
            for row in candidates:
                task = self.task_from_row(conn, row)
                self._validate_stored_backoff(task)
                if self._paused(conn, task.intent.owner_id) or self.clock() < task.not_before_wall_seconds:
                    continue
                if task.attempts >= task.intent.retry.max_attempts:
                    self._block_without_process(conn, run, task, "attempt-limit")
                    continue
                if not self._remaining(conn, task):
                    self._block_without_process(conn, run, task, "attempt.budget_exhausted")
                    continue
                eligible.append(task)
            if len(pending) >= policy.max_pending_candidates:
                return None
            if not eligible:
                return None
            task = eligible[0]
            previous = self._last_attempt(conn, task.task_id)
            parent = previous.attempt_id if previous and previous.status in (AttemptStatus.REJECTED, AttemptStatus.EXPIRED, AttemptStatus.INTERRUPTED) else None
            number = conn.execute("SELECT COALESCE(MAX(number),0)+1 FROM attempts WHERE task_id=?",
                                  (task.task_id,)).fetchone()[0]
            epoch = self._next_epoch(conn)
            lease = AttemptLease(task.task_id, "attempt-" + str(epoch), epoch, run.run_id, run.epoch, task.revision)
            intent = task.intent
            from .nextgen_work import ProcessEvidence
            claim_record = AttemptRecord(lease.attempt_id, task.task_id, parent, number,
                AttemptStatus.RETRY_WAIT if task.status is TaskStatus.RETRY_WAIT else AttemptStatus.PREPARED,
                dump(intent), epoch, run.run_id, run.epoch, task.revision, run.owner, None, self.clock(), None,
                None, None, None, Phase.LEASE)
            self._save_claim(conn, claim_record, active=True)
            conn.execute("UPDATE attempts SET committed_wall_seconds=? WHERE attempt_id=?",
                         (self.clock(), lease.attempt_id))
            conn.execute("UPDATE tasks SET attempts=attempts+1,active_attempt_id=?,lease_epoch=?,run_id=?,run_epoch=?," \
                         "revision=revision+1,status='running',wait_kind='none',not_before_wall_seconds=0," \
                         "reason=NULL,updated_wall_seconds=? WHERE task_id=? AND revision=?",
                         (lease.attempt_id, epoch, run.run_id, run.epoch, self.clock(), task.task_id, task.revision))
            self._event(conn, task.task_id, "attempt.claimed",
                        {"attempt": number, "budget": intent.budget.to_dict(), "priority": intent.priority},
                        attempt_id=lease.attempt_id)
            return Claim(lease, self._typed_task(conn, task.task_id), self._typed_attempt(conn, lease.attempt_id))
        return self._execute(select, write=True)

    def _remaining(self, conn, task: TaskRecord, *, now: float | None = None) -> bool:
        """The intake deadline is durable and cannot be refilled by a restart."""
        row = conn.execute("SELECT MIN(committed_wall_seconds) FROM attempts WHERE task_id=?", (task.task_id,)).fetchone()
        current = self.clock() if now is None else now
        return not (row and row[0] and current - self._bounded(row[0]) > task.intent.budget.seconds)

    def _next_epoch(self, conn):
        conn.execute("UPDATE runs SET lease_counter=lease_counter+1 WHERE singleton=1")
        return conn.execute("SELECT lease_counter FROM runs WHERE singleton=1").fetchone()[0]

    def _last_attempt(self, conn, task_id):
        row = conn.execute("SELECT * FROM attempts WHERE task_id=? ORDER BY number DESC LIMIT 1", (task_id,)).fetchone()
        return self.attempt_from_row(row) if row else None

    def _typed_attempt(self, conn, attempt_id):
        row = conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        if row is None:
            raise WorkError("attempt:not_found")
        return self.attempt_from_row(row)

    def record_component_process(self, lease: AttemptLease, identity: ProcessIdentity, *,
                                 component: str, correlation_id: str) -> None:
        """Additive mapping for every real builder/reviewer child."""
        if type(identity) is not ProcessIdentity or component not in {
            "builder", "technical", "client", "repair-builder", "scanner", "check"
        }:
            raise StoreError("program:process_identity")
        if not isinstance(correlation_id, str) or len(correlation_id) > 256 or any(ord(c) < 32 for c in correlation_id):
            raise StoreError("program:process_correlation")
        def observe(conn):
            self._fence_attempt(conn, lease)
            conn.execute("INSERT INTO component_processes VALUES(?,?,?,?,?)",
                (lease.attempt_id, canonical_json(identity.to_dict()), component, correlation_id, self.clock()))
        self._execute(observe, write=True)

    def component_processes(self, attempt_id: str) -> list[ProcessIdentity]:
        conn = self._connection()
        try:
            return [ProcessIdentity.from_dict(load_json_object(row[0])) for row in conn.execute(
                "SELECT identity_json FROM component_processes WHERE attempt_id=? ORDER BY rowid", (attempt_id,))]
        finally:
            self._close_connection(conn)

    def record_worker(self, lease: AttemptLease, identity: ProcessIdentity) -> None:
        if not isinstance(identity, ProcessIdentity):
            raise StoreError("worker:identity")
        def worker(conn):
            attempt = self._fence_attempt(conn, lease)
            if attempt.status not in (AttemptStatus.PREPARED, AttemptStatus.IMPLEMENTING,
                                      AttemptStatus.VERIFYING):
                raise StoreError("worker:not_executing")
            if attempt.worker is not None and attempt.worker != identity:
                raise StoreError("worker:identity_conflicts")
            conn.execute("UPDATE attempts SET worker_json=? WHERE attempt_id=? AND lease_epoch=?",
                         (canonical_json(identity.to_dict()), lease.attempt_id, lease.epoch))
            self._event(conn, lease.task_id, "attempt.worker_observed",
                        {"pid": identity.pid}, attempt_id=lease.attempt_id)
        self._execute(worker, write=True)

    def mark_intent_validated(self, lease: AttemptLease, intent: WorkIntent) -> None:
        def validate(conn):
            attempt = self._fence_attempt(conn, lease)
            stored = WorkIntent.from_dict(load_json_object(attempt.intent_json))
            if stored != intent or stored.task_id != attempt.task_id:
                raise StoreError("intent:authorization_checkpoint")
            fingerprint = conn.execute("SELECT task_fingerprint FROM attempts WHERE attempt_id=?",
                                       (lease.attempt_id,)).fetchone()[0]
            if stored.intent_digest != fingerprint:
                raise StoreError("intent:authorization_fingerprint")
            if attempt.status not in (AttemptStatus.PREPARED, AttemptStatus.RETRY_WAIT):
                return
            conn.execute("UPDATE attempts SET phase='validate_intent' WHERE attempt_id=? "
                         "AND lease_epoch=? AND phase IN ('lease','validate_intent')",
                         (lease.attempt_id, lease.epoch))
            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                raise StoreError("intent:phase_fencing")
        self._execute(validate, write=True)

    def checkpoint(self, lease: AttemptLease) -> None:
        """Fresh wall/run/attempt fence immediately before an external dispatch."""
        if not isinstance(lease, AttemptLease):
            raise StoreError("attempt:invalid_lease")
        self._execute(lambda conn: self._fence_attempt(conn, lease), write=True)

    def _candidate_pending(self, conn, task: TaskRecord, attempt: AttemptRecord):
        """Validate only the additive detached-candidate pending representation."""
        from .nextgen_program_store import CandidateRef
        row = conn.execute("SELECT pending_json FROM attempts WHERE attempt_id=?", (attempt.attempt_id,)).fetchone()
        if row is None or row[0] is None:
            return None
        value = load_json_object(row[0])
        if set(value) != {"schema_version", "attempt_id", "candidate_digest", "tail_sha256",
                         "observations", "candidate_ref"} or value["schema_version"] != 1:
            raise StoreError("program:candidate_pending_schema")
        candidate = CandidateRef.from_dict(value["candidate_ref"])
        if (value["attempt_id"], value["candidate_digest"]) != (attempt.attempt_id, candidate.candidate_digest) \
                or task.candidate_digest != candidate.candidate_digest \
                or (candidate.task_id, candidate.attempt_id, candidate.lease_epoch,
                    candidate.run_id, candidate.run_epoch) != (
                    task.task_id, attempt.attempt_id, attempt.lease_epoch, attempt.run_id, attempt.run_epoch) \
                or candidate.intent_digest != task.intent.intent_digest \
                or not isinstance(value["tail_sha256"], str) or not value["tail_sha256"].startswith("sha256:") \
                or not isinstance(value["observations"], dict):
            raise StoreError("program:candidate_pending_lineage")
        return candidate

    def generation_candidate(self, lease: AttemptLease):
        """Read the exact detached candidate under the current review claim."""
        def read(conn):
            attempt = self._typed_attempt(conn, lease.attempt_id)
            task = self._typed_task(conn, lease.task_id)
            candidate = self._candidate_pending(conn, task, attempt)
            if candidate is None or task.status is not TaskStatus.REVIEW_WAIT:
                raise StoreError("program:no_detached_candidate")
            return self._generation_execution(lease).candidate
        return self._execute(read)

    def _composition_step_usage(self, lease: AttemptLease, execution: Any,
                                result: Any, *, expected_correlation: str | None = None,
                                exclude_current_reservation: bool = False,
                                records: list | None = None) -> int:
        """Revalidate the shared builder/review ledger at detached admission."""
        from .nextgen_program_store import ProgramStoreError, _step_bound
        intent = self._typed_intent_for_lease(lease)
        try:
            history = self.program().records(lease) if records is None else records
            return _step_bound(execution, result, history, intent.budget.steps,
                               expected_correlation=expected_correlation,
                               exclude_current_reservation=exclude_current_reservation)
        except ProgramStoreError as exc:
            if str(exc) == "program:step_budget_exhausted":
                raise StoreError(str(exc)) from exc
            raise

    def _reserve_generation_review(self, lease: AttemptLease, execution: Any,
                                   result: Any, correlation_id: str) -> None:
        from .nextgen_program_store import ProgramStoreError, ReviewStepReservation
        reservation = ReviewStepReservation(
            "review:" + lease.attempt_id + ":" + correlation_id,
            execution.candidate.generation_id, correlation_id)
        try:
            self.program().reserve_generation_review(lease, reservation, execution, result,
                                                     self._typed_intent_for_lease(lease).budget.steps)
        except ProgramStoreError as exc:
            # Only this typed resource failure enters the existing non-pass
            # path. Chain and candidate-binding failures stay terminal.
            if str(exc) != "program:step_budget_exhausted":
                raise
            raise StoreError(str(exc)) from exc

    def _review_admission_error(self, error: WorkError):
        """Preserve only the shared-lock sentinel at the typed store API."""
        if isinstance(error, StoreError):
            return error
        if str(error) == "program:review_admission_fenced":
            return StoreError(str(error))
        return StoreError("store:untrusted_data")

    def _generation_program_error(self, error: WorkError):
        """Map sidecar refusals to the store's typed domain without coercion."""
        if isinstance(error, StoreError):
            return error
        if str(error) in {"program:review_admission_fenced", "program:step_budget_exhausted"}:
            return StoreError(str(error))
        return StoreError("store:untrusted_data")

    def _generation_parent_clean(self, conn, lease: AttemptLease, task: TaskRecord) -> None:
        row = conn.execute("SELECT pending_json,result_json,review_json FROM attempts WHERE attempt_id=?",
                           (lease.attempt_id,)).fetchone()
        outbox = conn.execute("SELECT 1 FROM outbox WHERE task_id=? OR attempt_id=? LIMIT 1",
                              (lease.task_id, lease.attempt_id)).fetchone()
        if row is None or row[0] is not None or row[1] is not None or row[2] is not None \
                or task.candidate_digest is not None or outbox is not None:
            raise StoreError("program:generation_parent_conflict")

    def _validate_builder_process(self, lease: AttemptLease, intent: Any, execution: Any, generation_id: str):
        builder = [item for item in execution.processes if item.observation.component == "builder"]
        if len(builder) != 1 or builder[0].observation.identity.pid <= 1:
            raise StoreError("program:builder_evidence")
        process = builder[0]
        observation, evidence = process.observation, process.evidence
        registered = self.component_processes(lease.attempt_id)
        if any(item.pid <= 1 for item in registered) or observation.identity not in registered:
            raise StoreError("program:unobserved_builder")

        def row_for(conn):
            return conn.execute("SELECT component,correlation_id FROM component_processes "
                                "WHERE attempt_id=? AND identity_json=?", (lease.attempt_id,
                                canonical_json(observation.identity.to_dict()))).fetchone()

        row = self._execute(row_for)
        if row is None:
            raise StoreError("program:unobserved_builder")
        if (row["component"] != "builder" or row["correlation_id"] != "generation:" + lease.attempt_id
                or observation.component != "builder"
                or observation.request_id != "gen-" + lease.attempt_id
                or observation.correlation_id != "generation:" + lease.attempt_id
                or observation.generation_id != generation_id
                or observation.identity != evidence.identity
                or observation.argv_sha256 != evidence.argv_sha256
                or observation.started_wall_seconds != evidence.started_wall_seconds
                or observation.started_monotonic != evidence.started_monotonic
                or evidence.candidate_sha != intent.parent_base_sha
                or type(evidence.waiter_observed_exit) is not bool or not evidence.waiter_observed_exit
                or type(evidence.group_reaped) is not bool or not evidence.group_reaped
                or type(evidence.exit_code) is not int):
            raise StoreError("program:builder_evidence")
        return process

    def _checkpoint_generation_lineage(self, lease: AttemptLease) -> None:
        """Lineage/owner/run fence for an already-admitted wall budget."""
        if not isinstance(lease, AttemptLease):
            raise StoreError("attempt:invalid_lease")
        self._execute(lambda conn: self._fence_attempt_lineage(conn, lease), write=True)

    def _checkpoint_terminal_nonpass(self, lease: AttemptLease) -> None:
        """Fence a canonical non-pass onto one exact budget-blocked parent."""
        if not isinstance(lease, AttemptLease):
            raise StoreError("attempt:invalid_lease")

        def validate(conn):
            attempt, task = self._fence_attempt_lineage(conn, lease, terminal_process=True)
            if not (attempt.status is AttemptStatus.BLOCKED and task.status is TaskStatus.BLOCKED
                    and task.reason == "attempt.budget_exhausted"
                    and task.active_attempt_id is None and task.lease_epoch == 0
                    and (task.run_id, task.run_epoch) == (lease.run_id, lease.run_epoch)):
                raise StoreError("program:terminal_nonpass_fenced")
            self._generation_parent_clean(conn, lease, task)

        self._execute(validate, write=True)

    def _deadline_candidate_execution(self, lease: AttemptLease, nonpass: Any, intent: Any):
        """Validate the exact sealed candidate_ready result for a deadline non-pass."""
        from .nextgen_program_store import (
            CandidateRef, GenerationExecution, read_composition_file,
        )
        from .nextgen_review_artifact import ReviewArtifact
        try:
            root = (self.directory / "composition").resolve(strict=True)
        except (OSError, RuntimeError):
            # A missing/replaced private composition root is an unavailable
            # proof, never a raw path-bearing filesystem exception.
            raise StoreError("program:nonpass_result_identity") from None
        try:
            result = find_generation_result(nonpass, root)
        except StoreError as exc:
            raise StoreError("program:nonpass_result_identity") from exc
        expected = root / "executor" / ("gen-" + lease.attempt_id) / "results" / (
            "gen-" + lease.attempt_id + ".json")
        if set(result) != _GENERATION_RESULT_FIELDS \
                or result.get("format") != "nextgen.execution-result.v1" \
                or result.get("request_id") != "gen-" + lease.attempt_id \
                or result.get("status") != "candidate_ready" \
                or result.get("execution_result_path") != str(expected) \
                or Path(nonpass.result_path) != expected \
                or not isinstance(result.get("reason"), str) \
                or not 0 < len(result["reason"]) <= 160 \
                or not isinstance(result.get("builder_provider_identity"), str) \
                or not result["builder_provider_identity"] \
                or not isinstance(result.get("builder_model_identity"), str) \
                or not result["builder_model_identity"]:
            raise StoreError("program:nonpass_result_identity")
        candidate_sha = result.get("candidate_sha")
        artifact_value = result.get("artifact_path")
        if not isinstance(candidate_sha, str) or len(candidate_sha) != 40 \
                or any(char not in "0123456789abcdef" for char in candidate_sha) \
                or not isinstance(artifact_value, str) or not artifact_value:
            raise StoreError("program:nonpass_result_identity")
        artifact_path = Path(artifact_value)
        if not artifact_path.is_absolute():
            raise StoreError("program:nonpass_result_identity")
        try:
            artifact_relative = artifact_path.relative_to(root)
        except ValueError as exc:
            raise StoreError("program:nonpass_result_identity") from exc
        if artifact_path != root / artifact_relative:
            raise StoreError("program:nonpass_result_identity")
        try:
            raw_artifact, _digest, _info = read_composition_file(root, artifact_relative)
            artifact = ReviewArtifact(artifact_path)
            view = artifact.validated_read()
        except (OSError, ValueError, TypeError, KeyError, WorkError) as exc:
            if isinstance(exc, StoreError):
                raise
            raise StoreError("program:nonpass_result_identity") from exc
        if view.candidate.candidate_sha != candidate_sha \
                or view.candidate.parent_sha != intent.parent_base_sha:
            raise StoreError("program:nonpass_result_identity")
        if len(nonpass.processes) != 1:
            raise StoreError("program:nonpass_process_identity")
        builder = nonpass.processes[0]
        generation_id = self._generation_identity(lease)
        observation, evidence = builder.observation, builder.evidence
        if (observation.component != "builder" or observation.generation_id != generation_id
                or observation.request_id != "gen-" + lease.attempt_id
                or observation.correlation_id != "generation:" + lease.attempt_id
                or observation.identity.pid <= 1
                or observation.argv_sha256 != evidence.argv_sha256
                or observation.started_wall_seconds != evidence.started_wall_seconds
                or observation.started_monotonic != evidence.started_monotonic
                or evidence.candidate_sha != intent.parent_base_sha
                or type(evidence.waiter_observed_exit) is not bool or not evidence.waiter_observed_exit
                or type(evidence.group_reaped) is not bool or not evidence.group_reaped
                or type(evidence.exit_code) is not int):
            raise StoreError("program:nonpass_process_identity")
        registered = self.component_processes(lease.attempt_id)
        if any(item.pid <= 1 for item in registered) or observation.identity not in registered:
            raise StoreError("program:nonpass_process_identity")

        def row_for(conn):
            return conn.execute("SELECT component,correlation_id FROM component_processes "
                                "WHERE attempt_id=? AND identity_json=?", (lease.attempt_id,
                                canonical_json(observation.identity.to_dict()))).fetchone()

        row = self._execute(row_for)
        if row is None or row["component"] != "builder" \
                or row["correlation_id"] != "generation:" + lease.attempt_id:
            raise StoreError("program:nonpass_process_identity")
        ref = CandidateRef.create(lease, intent.intent_digest, intent.parent_base_sha,
            candidate_sha=candidate_sha, artifact_path=str(artifact_path),
            artifact_sha256=hashlib.sha256(raw_artifact.rstrip(b"\n")).hexdigest(),
            input_sha256=view.input_sha256, body_sha256=view.body_sha256, tail_sha256=view.tail_sha256)
        execution = GenerationExecution(ref, (builder,), nonpass.result_sha256, nonpass.result_path)
        try:
            _reopened, generation_result = self._reopen_generation(execution)
            self._composition_step_usage(lease, execution, generation_result)
        except StoreError as exc:
            if str(exc) == "program:step_budget_exhausted":
                raise
            raise StoreError("program:nonpass_result_identity") from exc
        return execution, generation_result

    def review_pending(self, lease: AttemptLease) -> ReviewTransmission:
        # The shared admission fence covers reservation, duplicate-request
        # rechecking and creation of the transmission. Otherwise a second store
        # could allocate another pair between those steps and reviewer launch.
        try:
            with self.program().review_admission():
                return self._review_pending(lease)
        except WorkError as exc:
            raise self._review_admission_error(exc) from exc

    def _review_pending(self, lease: AttemptLease) -> ReviewTransmission:
        """Reserve/debit a pair under ``review_admission`` and persist it."""
        correlation = digest_json({"attempt": lease.attempt_id, "run": lease.run_id,
            "epoch": lease.epoch, "task": lease.task_id})
        # Ordinary Phase2 reviews have no detached generation ledger. A detached
        # candidate must reserve its pair before this method returns to a caller
        # that can create either reviewer process.
        try:
            candidate = self.generation_candidate(lease)
        except StoreError as exc:
            if str(exc) != "program:no_detached_candidate":
                raise
            candidate = None
        if candidate is not None:
            reserved_execution = self._generation_execution(lease)
            reserved_result = self._reopen_generation(reserved_execution)[1]
            self._reserve_generation_review(lease, reserved_execution, reserved_result, correlation)

        def pending(conn):
            attempt = self._fence_attempt(conn, lease)
            task = self._typed_task(conn, lease.task_id)
            candidate = self._candidate_pending(conn, task, attempt)
            correlation = digest_json({"attempt": lease.attempt_id, "run": lease.run_id,
                "epoch": lease.epoch, "task": lease.task_id})
            if task.status is not TaskStatus.REVIEW_WAIT or (attempt.result_json is None and candidate is None):
                raise StoreError("review:no_candidate")
            if candidate is None:
                result = ExecutionResult.from_dict(load_json_object(attempt.result_json))
                if result.attempt_id != lease.attempt_id or result.run_id != attempt.run_id or result.lease_epoch != attempt.lease_epoch:
                    raise StoreError("review:result_lineage")
            transmission = ReviewTransmission(lease.attempt_id, correlation, task.candidate_digest,
                lease.run_id if candidate is not None else attempt.run_id,
                lease.run_epoch if candidate is not None else attempt.run_epoch, lease.epoch)
            if attempt.review_json is not None:
                saved = ReviewTransmission.from_dict(load_json_object(attempt.review_json))
                expected = digest_json({"attempt": saved.attempt_id, "run": saved.run_id,
                    "epoch": saved.lease_epoch, "task": lease.task_id})
                if saved != ReviewTransmission(lease.attempt_id, expected, task.candidate_digest,
                        saved.run_id, saved.run_epoch, saved.lease_epoch):
                    raise StoreError("review:duplicate_request")
                if saved == transmission or candidate is None:
                    return saved
                # A recovered detached candidate has a new admission. Its old
                # builder lease is immutable, while reviewer correlation must
                # belong to the currently fenced owner, not the fenced old run.
                conn.execute("UPDATE attempts SET review_json=?,phase='whole_body_review' "
                             "WHERE attempt_id=? AND result_json IS NULL",
                             (dump(transmission), lease.attempt_id))
                if conn.execute("SELECT changes()").fetchone()[0] != 1:
                    raise StoreError("review:duplicate_request")
                return transmission
            if candidate is None:
                conn.execute("UPDATE attempts SET review_json=?,phase='whole_body_review' "
                             "WHERE attempt_id=? AND result_json=?",
                             (dump(transmission), lease.attempt_id, attempt.result_json))
            else:
                conn.execute("UPDATE attempts SET review_json=?,phase='whole_body_review' "
                             "WHERE attempt_id=? AND result_json IS NULL",
                             (dump(transmission), lease.attempt_id))
            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                raise StoreError("review:duplicate_request")
            return transmission
        return self._execute(pending, write=True)

    def fail_before_tool(self, lease: AttemptLease, reason: str) -> None:
        """A denied/invalid setup does not consume a real execution attempt."""
        def deny(conn):
            attempt = self._fence_attempt(conn, lease)
            if attempt.worker is not None:
                raise StoreError("attempt:tool_already_dispatched")
            if not isinstance(reason, str) or not reason or len(reason) > 160:
                raise StoreError("attempt:invalid_reason")
            conn.execute("UPDATE attempts SET active=0,status='blocked',claim_json=?,phase='validate_intent',ended_wall_seconds=? "
                         "WHERE attempt_id=? AND active=1", (canonical_json({**load_json_object(conn.execute("SELECT claim_json FROM attempts WHERE attempt_id=?", (lease.attempt_id,)).fetchone()[0]), "reason": reason}),
                         self.clock(), lease.attempt_id))
            conn.execute("UPDATE tasks SET status='queued',wait_kind='none',not_before_wall_seconds=0,"
                         "active_attempt_id=NULL,lease_epoch=0,run_id=NULL,run_epoch=NULL,attempts=attempts-1,"
                         "reason=?,updated_wall_seconds=?,revision=revision+1 WHERE task_id=?",
                         (reason, self.clock(), lease.task_id))
            self._event(conn, lease.task_id, "attempt.denied_before_tool", {"reason": reason}, attempt_id=lease.attempt_id)
        self._execute(deny, write=True)

    def resolve_review_unavailable(self, lease: AttemptLease, verdict: ReviewVerdict, *, fingerprint: str | None):
        """Reviewer outage is visible and bounded; its verdict is not acceptance."""
        def resolve(conn):
            attempt = self._fence_attempt(conn, lease)
            task = self._typed_task(conn, lease.task_id)
            if (task.status is not TaskStatus.REVIEW_WAIT or task.candidate_digest != verdict.reviewed_candidate_digest
                    or attempt.review_json is None or attempt.result_json is None):
                raise StoreError("review:unavailable_fencing")
            pending = ReviewTransmission.from_dict(load_json_object(attempt.review_json))
            if pending.status != "pending" or pending.attempt_id != lease.attempt_id:
                raise StoreError("review:unavailable_lineage")
            if verdict.status != "inconclusive" or not verdict.reason:
                raise StoreError("review:unavailable_status")
            conn.execute("UPDATE attempts SET review_json=? WHERE attempt_id=?", (dump(verdict), lease.attempt_id))
            self._retry_or_block(conn, task, "inconclusive", fingerprint,
                                verdict.reason, ExecutionResult.from_dict(load_json_object(attempt.result_json)))
            conn.execute("UPDATE attempts SET review_json=? WHERE attempt_id=?", (dump(verdict), lease.attempt_id))
        self._execute(resolve, write=True)

    def _fence_attempt_lineage(self, conn, lease: AttemptLease, *, terminal_process: bool = False) -> tuple[AttemptRecord, TaskRecord]:
        registry = conn.execute("SELECT run_id,epoch,owner_json,expires FROM runs WHERE singleton=1").fetchone()
        if registry is None or registry["run_id"] != lease.run_id or registry["epoch"] != lease.run_epoch:
            raise StoreError("run:stale_or_not_owned")
        self.fence_run(conn, RunLease(registry["run_id"], registry["epoch"],
            ProcessIdentity.from_dict(load_json_object(registry["owner_json"])), registry["expires"]))
        registry_epoch = conn.execute("SELECT epoch FROM runs WHERE singleton=1").fetchone()[0]
        attempt = self._typed_attempt(conn, lease.attempt_id)
        task = self._typed_task(conn, lease.task_id)
        program = conn.execute("SELECT intent_json FROM intake WHERE task_id=?", (lease.task_id,)).fetchone()
        if program is None or attempt.intent_json != program[0]:
            raise StoreError("attempt:intent_lineage")
        exact_attempt = (attempt.attempt_id, attempt.task_id, attempt.lease_epoch,
                         attempt.run_id, attempt.run_epoch, attempt.task_revision) == (
                         lease.attempt_id, lease.task_id, lease.epoch,
                         lease.run_id, lease.run_epoch, lease.task_revision)
        budget_blocked = terminal_process and exact_attempt \
            and attempt.status is AttemptStatus.BLOCKED and task.status is TaskStatus.BLOCKED \
            and task.reason == "attempt.budget_exhausted" and task.active_attempt_id is None \
            and task.lease_epoch == 0 and (task.run_id, task.run_epoch) == (lease.run_id, lease.run_epoch)
        if (not budget_blocked and (attempt.status not in (AttemptStatus.PREPARED, AttemptStatus.RETRY_WAIT, AttemptStatus.IMPLEMENTING, AttemptStatus.VERIFYING,
                                  AttemptStatus.WHOLE_BODY_REVIEW, AttemptStatus.TAIL_REREVIEW)
                or tuple((attempt.attempt_id, attempt.task_id, attempt.lease_epoch,
                          task.run_id if task.status is TaskStatus.REVIEW_WAIT else attempt.run_id,
                          task.run_epoch if task.status is TaskStatus.REVIEW_WAIT else attempt.run_epoch,
                          attempt.task_revision))
                != (lease.attempt_id, lease.task_id, lease.epoch, lease.run_id, lease.run_epoch, lease.task_revision)
                or task.active_attempt_id != attempt.attempt_id or task.lease_epoch != lease.epoch
                or task.lease_epoch <= 0)):
            raise StoreError("attempt:stale_or_wrong_task")
        if task.status is not TaskStatus.REVIEW_WAIT and attempt.owner.pid != os.getpid() and not self.pid_alive(attempt.owner):
            conn.execute("UPDATE attempts SET active=0,status='stale' WHERE attempt_id=?", (attempt.attempt_id,))
            raise StoreError("attempt:owner_uncertain")
        return attempt, task

    def _checkpoint_terminal_process(self, lease: AttemptLease, process) -> None:
        """Fence only matching stopped-builder evidence after a task deadline.

        No caller payload reaches candidate/review admission through this
        helper. Run/attempt/epoch/task/owner/intent checks are retained. The
        only additional accepted phase is the exact durable budget-blocked
        state emitted by the ordinary exhausted fence; only ``_remaining``
        itself is not consulted again.
        """
        from .nextgen_program_store import ComponentEvidence
        if not isinstance(lease, AttemptLease) or type(process) is not ComponentEvidence:
            raise StoreError("program:terminal_process_contract")
        def stopped(conn):
            attempt, task = self._fence_attempt_lineage(conn, lease, terminal_process=True)
            observation, evidence = process.observation, process.evidence
            generation = digest_json({"run_id": lease.run_id, "run_epoch": lease.run_epoch,
                "attempt_id": lease.attempt_id, "lease_epoch": lease.epoch, "task_id": lease.task_id,
                "intent_digest": task.intent.intent_digest, "parent_base_sha": task.intent.parent_base_sha})
            registered = conn.execute("SELECT component,correlation_id FROM component_processes "
                "WHERE attempt_id=? AND identity_json=?", (lease.attempt_id,
                    canonical_json(observation.identity.to_dict()))).fetchone()
            pending = conn.execute("SELECT pending_json FROM attempts WHERE attempt_id=?",
                                   (lease.attempt_id,)).fetchone()[0]
            blocked = attempt.status is AttemptStatus.BLOCKED and task.status is TaskStatus.BLOCKED
            if (not blocked
                    or task.candidate_digest is not None
                    or pending is not None or attempt.result_json is not None
                    or attempt.review_json is not None or registered is None
                    or registered["component"] != "builder"
                    or registered["correlation_id"] != "generation:" + lease.attempt_id
                    or observation.component != "builder"
                    or observation.request_id != "gen-" + lease.attempt_id
                    or observation.correlation_id != "generation:" + lease.attempt_id
                    or observation.generation_id != generation
                    or observation.identity != evidence.identity
                    or observation.argv_sha256 != evidence.argv_sha256
                    or observation.started_wall_seconds != evidence.started_wall_seconds
                    or observation.started_monotonic != evidence.started_monotonic
                    or evidence.candidate_sha != task.intent.parent_base_sha
                    or not evidence.waiter_observed_exit or not evidence.group_reaped):
                raise StoreError("program:terminal_process_fencing")
            return attempt
        self._execute(stopped)

    def _fence_attempt(self, conn, lease: AttemptLease) -> AttemptRecord:
        attempt, task = self._fence_attempt_lineage(conn, lease)
        if not self._remaining(conn, task):
            conn.execute("UPDATE attempts SET active=0,status='blocked' WHERE attempt_id=?", (attempt.attempt_id,))
            self._block_without_process(conn, None, task, "attempt.budget_exhausted")
            raise StoreError("attempt:budget_exhausted")
        return attempt

    def _validate_stored_backoff(self, task):
        if task.status is TaskStatus.RETRY_WAIT and (task.wait_kind is not WaitKind.BACKOFF
                or task.not_before_wall_seconds < 0 or task.not_before_wall_seconds > self.clock() + 86400):
            raise StoreError("store:invalid_backoff")

    def prepare_execution(self, lease: AttemptLease, before: Mapping[str, str | None]) -> None:
        def prepare(conn):
            attempt = self._fence_attempt(conn, lease)
            if attempt.status not in (AttemptStatus.PREPARED, AttemptStatus.RETRY_WAIT):
                raise StoreError("execution:not_prepared")
            if not before or len(before) > 1024:
                raise StoreError("execution:evidence_paths")
            intent = WorkIntent.from_dict(load_json_object(attempt.intent_json))
            if tuple(before) != intent.evidence_paths or any(v is not None and (not isinstance(v, str) or len(v) != 64) for v in before.values()):
                raise StoreError("execution:effect_binding")
            conn.execute("UPDATE attempts SET status='implementing',before_json=?,phase='implement' WHERE attempt_id=?", (
                canonical_json(dict(before)), lease.attempt_id))
        self._execute(prepare, write=True)

    def _save_claim(self, conn, attempt: AttemptRecord, *, active: bool) -> None:
        claim = dump({
            "parent_attempt_id": attempt.parent_attempt_id, "worker_json": dump(attempt.worker),
            "owner_json": dump(attempt.owner), "result_json": attempt.result_json,
            "review_json": attempt.review_json, "reason": attempt.reason,
            "intent_json": attempt.intent_json, "task_revision": attempt.task_revision,
            "ended_wall_seconds": attempt.ended_wall_seconds,
            "started_wall_seconds": attempt.started_wall_seconds})
        # intent/owner are kept as canonical columns and never dynamically evaluated.
        conn.execute("INSERT INTO attempts(attempt_id,task_id,number,active,lease_epoch,run_id,run_epoch,task_fingerprint,status,claim_json)" \
                     " VALUES(?,?,?,?,?,?,?,?,?,?)", (attempt.attempt_id, attempt.task_id, attempt.number, active,
                     attempt.lease_epoch, attempt.run_id, attempt.run_epoch, WorkIntent.from_dict(
                        load_json_object(attempt.intent_json)).intent_digest, attempt.status.value, claim))

    def _block_without_process(self, conn, run, task, reason):
        conn.execute("UPDATE tasks SET status='blocked',reason=?,active_attempt_id=NULL,lease_epoch=0," \
                     "revision=revision+1,wait_kind='none',not_before_wall_seconds=0 WHERE task_id=?", (reason, task.task_id))
        self._event(conn, task.task_id, "task.blocked", {"reason": reason})

    def observe_generation(self, lease: AttemptLease, execution: Any):
        """Persist a detached candidate, or one typed expired terminal outcome.

        The deadline decision uses one store-clock sample inside the shared
        admission. A candidate is never admitted when the durable task wall
        budget is already exhausted; the parent is blocked explicitly (no
        raise-rollback) and the caller receives an exact unknown non-pass
        bound to the sealed result and registered builder evidence.
        """
        from .nextgen_program_store import CandidateRef, GenerationExecution, GenerationNonpass
        if type(execution) is not GenerationExecution or not isinstance(execution.candidate, CandidateRef):
            raise StoreError("program:candidate_contract")
        try:
            candidate = execution.candidate
            intent = self._typed_intent_for_lease(lease)
            if not candidate.same_lineage(lease, intent.intent_digest, candidate.parent_base_sha):
                raise StoreError("program:candidate_lineage")
            reopened, generation_result = self._reopen_generation(execution)
            self._composition_step_usage(lease, execution, generation_result)
            generation_id = self._generation_identity(lease)
            builder = self._validate_builder_process(lease, intent, execution, generation_id)
            nonpass = GenerationNonpass(generation_id, "unknown", _DEADLINE_EXPIRED_REASON,
                                        (builder,), str(Path(execution.result_path)), execution.result_sha256)
            with self.program().review_admission():
                history = self.program().records(lease)
                if any(item["kind"] == "candidate" for item in history):
                    raise StoreError("program:generation_candidate_conflict")
                if any(item["kind"] in {"nonpass", "reviewed"} for item in history):
                    raise StoreError("program:generation_phase_conflict")
                self._composition_step_usage(lease, execution, generation_result, records=history)
                now = self.clock()

                def inspect(conn):
                    attempt, task = self._fence_attempt_lineage(conn, lease, terminal_process=True)
                    self._generation_parent_clean(conn, lease, task)
                    blocked = attempt.status is AttemptStatus.BLOCKED and task.status is TaskStatus.BLOCKED
                    if not blocked and task.status is not TaskStatus.RUNNING:
                        raise StoreError("program:unexpected_candidate_phase")
                    return blocked, self._remaining(conn, task, now=now)

                blocked, remaining = self._execute(inspect, write=True)
                if blocked or not remaining:
                    if not blocked:
                        def expire(conn):
                            attempt, task = self._fence_attempt_lineage(conn, lease, terminal_process=True)
                            self._generation_parent_clean(conn, lease, task)
                            if attempt.status is AttemptStatus.BLOCKED and task.status is TaskStatus.BLOCKED:
                                return
                            if task.status is not TaskStatus.RUNNING:
                                raise StoreError("program:unexpected_candidate_phase")
                            if self._remaining(conn, task, now=now):
                                raise StoreError("program:generation_deadline_conflict")
                            conn.execute("UPDATE attempts SET active=0,status='blocked' "
                                         "WHERE attempt_id=? AND active=1 AND lease_epoch=?",
                                         (lease.attempt_id, lease.epoch))
                            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                                raise StoreError("program:stale_candidate_lease")
                            self._block_without_process(conn, None, task, "attempt.budget_exhausted")

                        self._execute(expire, write=True)
                    return nonpass

                def candidate_ready(conn):
                    attempt, task = self._fence_attempt_lineage(conn, lease)
                    if task.status is not TaskStatus.RUNNING:
                        raise StoreError("program:unexpected_candidate_phase")
                    pending = {"schema_version": 1, "attempt_id": lease.attempt_id,
                               "candidate_digest": candidate.candidate_digest,
                               "tail_sha256": read_result_digest(reopened),
                               "observations": {"detached:" + item["path"]: item["blob_oid"] for item in reopened.candidate.files},
                               "candidate_ref": candidate.to_dict()}
                    conn.execute("UPDATE attempts SET status='whole_body_review',pending_json=?,"
                                 "ended_wall_seconds=NULL,phase='whole_body_review',review_json=NULL "
                                 "WHERE attempt_id=? AND active=1 AND lease_epoch=? AND result_json IS NULL",
                        (canonical_json(pending), lease.attempt_id, lease.epoch))
                    if conn.execute("SELECT changes()").fetchone()[0] != 1:
                        raise StoreError("program:stale_candidate_lease")
                    conn.execute("UPDATE tasks SET status='review_wait',wait_kind='review',not_before_wall_seconds=0,"
                                 "candidate_digest=?,repeated_fingerprint=NULL,repeated_count=0,reason=NULL,"
                                 "updated_wall_seconds=?,revision=revision+1 WHERE task_id=?",
                                 (candidate.candidate_digest, self.clock(), lease.task_id))
                    if conn.execute("SELECT changes()").fetchone()[0] != 1:
                        raise StoreError("program:stale_candidate_task")
                    candidate_row = conn.execute("SELECT candidate_digest FROM tasks WHERE task_id=?", (lease.task_id,)).fetchone()
                    if candidate_row is None or candidate_row[0] != candidate.candidate_digest:
                        raise StoreError("program:stale_candidate_task")
                    self._event(conn, lease.task_id, "work.candidate_ready", {
                        "candidate": candidate.candidate_digest, "detached": True,
                        "parent_effects": "not-applicable-detached-generation"}, attempt_id=lease.attempt_id)

                # The wall decision above already succeeded under this shared
                # admission. Append only under a lineage/owner/run fence; never
                # re-check remaining budget or create a post-decision orphan.
                self.program(lease).append(lease, "candidate", execution,
                                           fence=self._checkpoint_generation_lineage)
                self._execute(candidate_ready, write=True)
                return None
        except WorkError as exc:
            raise self._generation_program_error(exc) from exc

    def _generation_identity(self, lease: AttemptLease) -> str:
        intent = self._typed_intent_for_lease(lease)
        return digest_json({"run_id": lease.run_id, "run_epoch": lease.run_epoch,
            "attempt_id": lease.attempt_id, "lease_epoch": lease.epoch, "task_id": lease.task_id,
            "intent_digest": intent.intent_digest, "parent_base_sha": intent.parent_base_sha})

    def record_generation_nonpass(self, lease: AttemptLease, nonpass: Any) -> None:
        """Record a real builder non-pass without adding a legacy result row."""
        from .nextgen_program_store import GenerationNonpass
        if type(nonpass) is not GenerationNonpass:
            raise StoreError("program:nonpass_lineage")
        try:
            if nonpass.generation_id != self._generation_identity(lease):
                raise StoreError("program:nonpass_lineage")
            intent = self._typed_intent_for_lease(lease)
            deadline = nonpass.status == "unknown" and nonpass.reason == _DEADLINE_EXPIRED_REASON
            if deadline and not nonpass.result_path:
                raise StoreError("program:nonpass_result_identity")
            deadline_candidate = False
            if nonpass.result_path:
                if deadline:
                    self._deadline_candidate_execution(lease, nonpass, intent)
                    deadline_candidate = True
                else:
                    try:
                        root = (self.directory / "composition").resolve(strict=True)
                    except (OSError, RuntimeError):
                        raise StoreError("program:nonpass_result_identity") from None
                    try:
                        result = find_generation_result(nonpass, root)
                    except StoreError as exc:
                        raise StoreError("program:nonpass_result_identity") from exc
                    if result.get("format") != "nextgen.execution-result.v1" \
                            or result.get("request_id") != "gen-" + lease.attempt_id \
                            or result.get("status") not in {"rejected", "cancelled", "inconclusive"} \
                            or result.get("candidate_sha") or result.get("artifact_path") \
                            or nonpass.status == "rejected" and result.get("status") != "rejected" \
                            or nonpass.status == "cancelled" and result.get("status") != "cancelled" \
                            or nonpass.status == "unknown" and result.get("status") == "candidate_ready":
                        raise StoreError("program:nonpass_result_identity")
            if nonpass.processes and not deadline_candidate:
                registered = self.component_processes(lease.attempt_id)
                evidence = nonpass.processes[0]
                if evidence.observation.request_id != "gen-" + lease.attempt_id \
                        or evidence.observation.identity not in registered:
                    raise StoreError("program:nonpass_process_identity")

            def finish(conn):
                # Choose the terminal path without first executing the ordinary
                # fence's blocking writes and then catching its exception.
                now = self.clock()
                attempt, task = self._fence_attempt_lineage(conn, lease, terminal_process=True)
                history = self.program().records(lease)
                if deadline_candidate and any(item["kind"] == "candidate" for item in history):
                    raise StoreError("program:terminal_candidate_conflict")
                budget_blocked = attempt.status is AttemptStatus.BLOCKED and task.status is TaskStatus.BLOCKED
                if budget_blocked:
                    if len(nonpass.processes) != 1:
                        raise StoreError("program:terminal_nonpass_process")
                    self._generation_parent_clean(conn, lease, task)
                    self._checkpoint_terminal_process(lease, nonpass.processes[0])
                    saved = [item["record"] for item in history if item["kind"] == "nonpass"]
                    exits = [item["record"] for item in history
                             if item["kind"] == "process" and "evidence" in item["record"]]
                    if saved != [nonpass.to_dict()] or exits != [nonpass.processes[0].to_dict()] \
                            or any(item["kind"] == "candidate" for item in history):
                        raise StoreError("program:terminal_nonpass_record")
                    # The ordinary exhausted fence has already durably blocked
                    # this exact attempt. Only validate/fill its sidecar truth;
                    # never fabricate another attempt, retry or legacy result.
                    return
                if deadline_candidate:
                    if task.status is not TaskStatus.RUNNING:
                        raise StoreError("program:nonpass_phase")
                    self._generation_parent_clean(conn, lease, task)
                    if self._remaining(conn, task, now=now):
                        raise StoreError("program:nonpass_result_identity")
                    # A sealed deadline non-pass arrives only after the parent
                    # block and exact terminal sidecar exist. Refuse a bare
                    # RUNNING parent without mutating it or leaving a block
                    # with no terminal proof.
                    raise StoreError("program:nonpass_phase")
                self._fence_attempt(conn, lease)
                task = self._typed_task(conn, lease.task_id)
                if task.status is not TaskStatus.RUNNING:
                    raise StoreError("program:nonpass_phase")
                self._retry_or_block(conn, task, "inconclusive" if nonpass.status == "cancelled"
                                     else "unknown", None, nonpass.reason or "program.nonpass")
            # generate() has already committed the exact non-pass sidecar record.
            # Recovery/exception paths use fail_generation below instead of replaying
            # an identical record under a new lease. Admission also keeps the
            # terminal sidecar and parent outcome from being interleaved.
            with self.program().review_admission():
                self._execute(finish, write=True)
        except WorkError as exc:
            raise self._generation_program_error(exc) from exc

    def fail_generation(self, lease: AttemptLease, reason: str) -> None:
        """UNKNOWN for a dispatched unavailable component; never a candidate."""
        if not isinstance(reason, str) or not reason or len(reason) > 160 \
                or reason == _DEADLINE_EXPIRED_REASON:
            # The reserved deadline reason requires the exact sealed result,
            # builder and step proof produced by observe_generation; a generic
            # adapter failure cannot mint it.
            reason = "program.unknown"
        from .nextgen_program_store import GenerationNonpass
        try:
            nonpass = GenerationNonpass(self._generation_identity(lease), "unknown", reason)
            with self.program().review_admission():
                history = self.program().records(lease)
                if any(item["kind"] == "candidate" for item in history):
                    raise StoreError("program:terminal_candidate_conflict")
                saved = [item["record"] for item in history if item["kind"] == "nonpass"]
                if saved:
                    if saved == [nonpass.to_dict()]:
                        return
                    raise StoreError("program:terminal_nonpass_conflict")
                now = self.clock()

                def inspect(conn):
                    attempt, task = self._fence_attempt_lineage(conn, lease, terminal_process=True)
                    if attempt.status is AttemptStatus.BLOCKED and task.status is TaskStatus.BLOCKED:
                        if task.reason != "attempt.budget_exhausted" or task.active_attempt_id is not None \
                                or task.lease_epoch != 0 \
                                or (task.run_id, task.run_epoch) != (lease.run_id, lease.run_epoch):
                            raise StoreError("program:generation_failure_phase")
                        self._generation_parent_clean(conn, lease, task)
                        return "blocked"
                    if task.status is not TaskStatus.RUNNING:
                        raise StoreError("program:generation_failure_phase")
                    self._generation_parent_clean(conn, lease, task)
                    return "active" if self._remaining(conn, task, now=now) else "expired"

                state = self._execute(inspect, write=True)
                if state == "blocked":
                    self.program().append(lease, "nonpass", nonpass, fence=self._checkpoint_terminal_nonpass)
                    return
                if state == "expired":
                    def block(conn):
                        attempt, task = self._fence_attempt_lineage(conn, lease, terminal_process=True)
                        if attempt.status is AttemptStatus.BLOCKED and task.status is TaskStatus.BLOCKED:
                            if task.reason != "attempt.budget_exhausted":
                                raise StoreError("program:generation_failure_phase")
                            return
                        if task.status is not TaskStatus.RUNNING:
                            raise StoreError("program:generation_failure_phase")
                        self._generation_parent_clean(conn, lease, task)
                        if self._remaining(conn, task, now=now):
                            raise StoreError("program:generation_failure_phase")
                        conn.execute("UPDATE attempts SET active=0,status='blocked' "
                                     "WHERE attempt_id=? AND active=1 AND lease_epoch=?",
                                     (lease.attempt_id, lease.epoch))
                        if conn.execute("SELECT changes()").fetchone()[0] != 1:
                            raise StoreError("program:generation_failure_phase")
                        self._block_without_process(conn, None, task, "attempt.budget_exhausted")

                    self._execute(block, write=True)
                    self.program().append(lease, "nonpass", nonpass, fence=self._checkpoint_terminal_nonpass)
                    return
                self.program().append(lease, "nonpass", nonpass, fence=self._checkpoint_generation_lineage)

                def fail(conn):
                    attempt, task = self._fence_attempt_lineage(conn, lease)
                    if task.status is not TaskStatus.RUNNING:
                        raise StoreError("program:generation_failure_phase")
                    self._retry_or_block(conn, task, "unknown", None, reason)

                self._execute(fail, write=True)
        except WorkError as exc:
            raise self._generation_program_error(exc) from exc

    def _generation_execution(self, lease: AttemptLease):
        """Reopen the sole immutable candidate chain for this exact attempt."""
        from .nextgen_work import AttemptLease
        from .nextgen_program_store import GenerationExecution
        intent = self._typed_intent_for_lease(lease)
        generations = []
        for item in self.program().records(lease):
            if item["kind"] != "candidate":
                continue
            execution = GenerationExecution.from_dict(item["record"])
            original = AttemptLease(**{
                name: item["lease"][name] for name in AttemptLease.__dataclass_fields__})
            if not execution.candidate.same_lineage(original, intent.intent_digest,
                                                    intent.parent_base_sha):
                raise StoreError("program:generation_record_lineage")
            generations.append(execution)
        if len(generations) != 1 or (generations[0].candidate.task_id, generations[0].candidate.attempt_id) != (
                lease.task_id, lease.attempt_id):
            raise StoreError("program:generation_result_identity")
        self._reopen_generation(generations[0])
        return generations[0]

    def _typed_intent_for_lease(self, lease: AttemptLease):
        if not isinstance(lease, AttemptLease):
            raise StoreError("program:lease")
        conn = self._connection()
        try:
            return self._typed_task(conn, lease.task_id).intent
        finally:
            self._close_connection(conn)

    def program(self, lease: AttemptLease | None = None):
        """One explicitly constructed sidecar for this private supervisor state."""
        if self._readonly:
            # The lazy child opens and initializes its own writable database.
            # Do not smuggle a mutation through an otherwise read-only handle.
            raise StoreError("store:read_only")
        from .nextgen_program_store import ProgramGenerationStore
        # Construction is parent-local state: two sidecars borrowing this same
        # root/OFD must never acquire independent admission bookkeeping.
        with self._lock:
            if self._closed:
                raise StoreError("store:closed")
            if getattr(self, "_closing", False):
                raise StoreError("store:closing")
            if getattr(self, "_program_store", None) is None:
                self._program_store = ProgramGenerationStore(self.directory / "composition", clock=self.clock,
                    fence=lambda lease: self._execute(lambda conn: self._fence_attempt(conn, lease)),
                    admission=self._root)
            return self._program_store

    def _reopen_generation(self, execution: Any):
        from .nextgen_program_store import GenerationExecution, ProgramStoreError
        from .nextgen_review_artifact import ReviewArtifact
        import hashlib
        import stat
        if type(execution) is not GenerationExecution:
            raise StoreError("program:execution_contract")
        try:
            candidate = execution.candidate
            root = (self.directory / "composition").resolve(strict=True)
            artifact_path = Path(candidate.artifact_path)
            if not artifact_path.is_absolute():
                raise StoreError("program:unowned_artifact")
            try:
                artifact_relative = artifact_path.relative_to(root)
            except ValueError as exc:
                raise StoreError("program:unowned_artifact") from exc
            if artifact_path != root / artifact_relative:
                raise StoreError("program:unowned_artifact")
            artifact = ReviewArtifact(artifact_path)
            read = artifact.validated_read()
            from .nextgen_program_store import read_composition_file
            raw, _digest, _info = read_composition_file(root, artifact_relative)
            if read.candidate.candidate_sha != candidate.candidate_sha \
                    or read.candidate.parent_sha != candidate.parent_base_sha \
                    or hashlib.sha256(raw.rstrip(b"\n")).hexdigest() != candidate.artifact_sha256 \
                    or (read.body_sha256, read.tail_sha256, read.input_sha256) != (
                        candidate.body_sha256, candidate.tail_sha256, candidate.input_sha256):
                raise StoreError("program:artifact_binding")
            process_commits = {item.evidence.candidate_sha for item in execution.processes}
            if process_commits - {candidate.candidate_sha, candidate.parent_base_sha} \
                    or candidate.parent_base_sha not in process_commits:
                raise StoreError("program:candidate_process_commit")
            result = find_generation_result(execution, root)
            expected_result = root / "executor" / ("gen-" + candidate.attempt_id) / "results" / (
                "gen-" + candidate.attempt_id + ".json")
            if Path(execution.result_path) != expected_result:
                raise StoreError("program:execution_result_identity")
            request_relative = Path("executor") / expected_result.parent.parent.name / (
                expected_result.parent.parent.name + "/executor-request.json")
            request_bytes, _request_digest, _request_info = read_composition_file(root, request_relative)
            from .nextgen_executor import ExecutorSpec
            executor_request = ExecutorSpec.parse(json.loads(request_bytes))
            if executor_request.request_id != "gen-" + candidate.attempt_id \
                    or executor_request.parent_sha != candidate.parent_base_sha \
                    or Path(executor_request.state_root) != expected_result.parent.parent \
                    or Path(executor_request.work_root) != root / "work" \
                    or request_bytes.rstrip(b"\n") != canonical_json(executor_request.as_dict()).encode("utf-8"):
                raise StoreError("program:generation_step_budget_receipt")
            if result.get("format") == "nextgen.execution-result.v1" and result.get("status") != "candidate_ready":
                raise StoreError("program:execution_nonpass")
            if result.get("format") == "nextgen.review-pipeline.v1" and result.get("status") != "accepted":
                raise StoreError("program:repair_nonpass")
            if hashlib.sha256(canonical_json(result).encode("utf-8")).hexdigest() != execution.result_sha256:
                raise StoreError("program:result_digest")
            if result.get("format") == "nextgen.execution-result.v1":
                from .nextgen_program_store import validate_generation_step_binding
                try:
                    validate_generation_step_binding(result, read.candidate.builder_body,
                                                    executor_request.budget)
                except ProgramStoreError as exc:
                    if str(exc) == "program:step_budget_exhausted":
                        raise StoreError(str(exc)) from exc
                    raise
            return read, result
        except (OSError, ValueError, TypeError, KeyError, WorkError) as exc:
            if isinstance(exc, StoreError):
                raise
            raise StoreError("program:artifact_reopen_failed") from exc

    def record_generation_review(self, lease: AttemptLease, observed: Any) -> None:
        """Keep all parent-evidence rejection failures in the store's type domain."""
        try:
            self._record_generation_review(lease, observed)
        except StoreError:
            raise
        except WorkError as exc:
            if str(exc) == "program:review_admission_fenced":
                raise StoreError(str(exc)) from exc
            raise StoreError("program:parent_evidence_rejected") from exc

    def _record_generation_review(self, lease: AttemptLease, observed: Any) -> None:
        """A reviewed candidate is an immutable hand-off, not parent integration."""
        from .nextgen_program_store import GenerationReview, ProgramReview
        if type(observed) is not ProgramReview or type(observed.review) is not GenerationReview:
            raise StoreError("program:review_contract")
        intent = self._typed_intent_for_lease(lease)
        ref = observed.review.candidate
        current_candidate = self.generation_candidate(lease)
        if current_candidate != ref or (ref.task_id, ref.attempt_id, ref.intent_digest) != (
                lease.task_id, lease.attempt_id, intent.intent_digest):
            raise StoreError("program:review_candidate_lineage")
        pending_transmission = self.review_pending(lease)
        fresh_id = observed.review.review_spec["request_id"].removeprefix("review-" + ref.attempt_id + "-")
        if observed.review.review_spec["parent_correlation_id"] != pending_transmission.correlation_id \
                or len(fresh_id) != 32 or any(char not in "0123456789abcdef" for char in fresh_id) \
                or observed.review.review_spec["request_id"] != "review-" + ref.attempt_id + "-" + fresh_id:
            raise StoreError("program:review_admission_identity")
        original = self._generation_execution(lease)
        evidence = observed.execution.processes if observed.execution is not None else ()
        reviewer_processes = tuple(item for item in evidence if item.observation.component != "builder")
        expected_execution = type(original)(ref, original.processes + reviewer_processes,
                                           original.result_sha256, original.result_path)
        if observed.execution is None or observed.execution != expected_execution:
            raise StoreError("program:execution_evidence_rebind")
        accepted = observed.review.verdict == "accepted"
        if observed.verdict.status != observed.review.verdict:
            raise StoreError("program:review_verdict_binding")
        admission = None
        if accepted:
            from .nextgen_program_adapter import (
                NextGenProgramAdapter, ParentReviewAdmission, _read_parent_response,
            )
            from .review_pipeline import _review_spec_binding
            if type(observed.admission) is not ParentReviewAdmission:
                raise StoreError("program:parent_admission_required")
            admission = observed.admission
            if type(admission._owner) is not NextGenProgramAdapter:
                raise StoreError("program:parent_admission_mismatch")
            expected_spec = admission._owner.composition_spec(
                intent, admission.spec.get("request_id", ""), pending_transmission.correlation_id,
                (self.directory / "composition") / "review")
            if admission._owner.admission(observed) is not admission \
                    or admission.lease != lease or admission.candidate != ref \
                    or admission.correlation_id != pending_transmission.correlation_id \
                    or admission.spec != observed.review.review_spec \
                    or admission.spec != _review_spec_binding(expected_spec) \
                    or admission.processes != reviewer_processes \
                    or len(admission.processes) != 2 \
                    or {item.observation.component for item in admission.processes} != {"technical", "client"} \
                    or any(item.observation.correlation_id != pending_transmission.correlation_id
                           for item in admission.processes) \
                    or admission.result_sha256 != observed.review.result_sha256:
                raise StoreError("program:parent_admission_mismatch")
            if any(not item.evidence.waiter_observed_exit or not item.evidence.group_reaped
                   or item.evidence.exit_code != 0 for item in evidence):
                raise StoreError("program:unconfirmed_process")
            registered = self.component_processes(lease.attempt_id)
            for component in ("builder", "technical", "client"):
                matches = [item for item in evidence if item.observation.component == component
                           and (component == "builder" or item.observation.request_id == getattr(
                               observed.review, component + "_session_id"))]
                if len(matches) != 1 or matches[0].observation.generation_id != ref.generation_id:
                    raise StoreError("program:review_process_binding")
            if observed.review.technical_session_id == observed.review.client_session_id \
                    or len({item.observation.identity for item in evidence}) != len(evidence) \
                    or {item.observation.component for item in evidence} != {"builder", "technical", "client"} \
                    or any(item.observation.identity not in registered for item in evidence):
                raise StoreError("program:reviewer_freshness")
        result, spec, artifact_read = self._reopen_review(
            lease, observed.review, admission=admission, intent=intent)
        from .nextgen_program_store import review_step_usage
        review_usage = review_step_usage(observed.review, result)
        if review_usage.steps_used > 2:
            raise StoreError("program:step_budget_exhausted")
        original_result = self._reopen_generation(original)[1]
        self._composition_step_usage(lease, original, original_result,
                                     expected_correlation=pending_transmission.correlation_id)
        if accepted:
            attempt = result.attempts[-1]
            if len(result.attempts) != 1 or attempt.verification_receipt_sha256 != admission.verification_sha256:
                raise StoreError("program:parent_verification_binding")
            for component in admission.processes:
                role = component.observation.component
                response = next(item for item in admission.responses if item.observation.component == role)
                _read_parent_response(spec, artifact_read, component.observation, response)
        def finish(conn):
            attempt = self._fence_attempt(conn, lease)
            task = self._typed_task(conn, lease.task_id)
            program = self._program(conn)
            run = conn.execute("SELECT epoch,status FROM runs WHERE singleton=1").fetchone()
            if program["status"] != "active" or program["control_action"] == "stop" \
                    or run["status"] != "active" or run["epoch"] != lease.run_epoch:
                raise StoreError("program:run_stopping")
            if task.status is not TaskStatus.REVIEW_WAIT or task.candidate_digest != ref.candidate_digest:
                raise StoreError("program:review_candidate_mismatch")
            pending = conn.execute("SELECT pending_json FROM attempts WHERE attempt_id=? AND active=1",
                (lease.attempt_id,)).fetchone()
            if pending is None or pending[0] is None:
                raise StoreError("program:missing_candidate_tail")
            tail = load_json_object(pending[0])
            if set(tail) != {"schema_version", "attempt_id", "candidate_digest", "tail_sha256",
                             "observations", "candidate_ref"} or tail["schema_version"] != 1 \
                    or tail["attempt_id"] != lease.attempt_id or tail["candidate_ref"] != ref.to_dict() \
                    or observed.verdict.whole_body_sha256.removeprefix("sha256:") != ref.input_sha256 \
                    or observed.verdict.tail_sha256 != tail["tail_sha256"] \
                    or observed.verdict.reviewed_candidate_digest != ref.candidate_digest:
                raise StoreError("program:review_body_tail_binding")
            if observed.verdict.reviewer_id in {"", task.intent.owner_id} \
                    or not observed.verdict.provider_identity.strip():
                raise StoreError("program:review_independence")
            # The review re-open above is intentionally outside this parent
            # transaction. Re-read the sidecar only after its write fence so a
            # reservation committed meanwhile cannot use the earlier snapshot
            # to admit an over-budget reviewed handoff.
            composition_records = self.program().records(lease)
            conn.execute("UPDATE attempts SET review_json=NULL,pending_json=NULL,phase='tail_rereview' "
                         "WHERE attempt_id=? AND active=1", (lease.attempt_id,))
            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                raise StoreError("program:review_fencing")
            if accepted:
                from .nextgen_program_store import ProgramStoreError, _step_bound
                try:
                    # Repeat the sealed builder/original-request accounting under this fence.
                    closing_result = self._reopen_generation(original)[1]
                    _step_bound(original, closing_result, composition_records, task.intent.budget.steps,
                                expected_correlation=pending_transmission.correlation_id)
                except ProgramStoreError as exc:
                    if str(exc) != "program:step_budget_exhausted":
                        raise
                    raise StoreError(str(exc)) from exc
                if review_usage.steps_used > 2:
                    raise StoreError("program:step_budget_exhausted")
                # This detached handoff never relies on generic Phase2
                # ``require_accepted`` for aggregate budget enforcement.
                if observed.execution is None:
                    raise StoreError("program:execution_evidence_missing")
                if result.candidate_sha != ref.candidate_sha or result.status != "accepted":
                    raise StoreError("program:repair_or_result_not_admissible")
                conn.execute("UPDATE attempts SET active=0,status='reviewed',phase='next' WHERE attempt_id=?", (lease.attempt_id,))
                conn.execute("UPDATE tasks SET status='reviewed',active_attempt_id=NULL,lease_epoch=0,"
                             "wait_kind='integration',run_id=NULL,run_epoch=NULL,reason=NULL,"
                             "updated_wall_seconds=?,revision=revision+1 WHERE task_id=?",
                             (self.clock(), lease.task_id))
                delivery_id = "generation:" + lease.attempt_id
                payload = {"task_id": lease.task_id, "attempt_id": lease.attempt_id, "status": "reviewed",
                    "candidate_ref": ref.to_dict(), "detached": True, "parent_effects": "not-applicable-detached-generation",
                    "fixture": task.intent.fixture, "integration": "pending-separate-integrator"}
                conn.execute("INSERT INTO outbox VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                    (delivery_id, "nextgen:" + delivery_id, lease.task_id, lease.attempt_id, "candidate",
                     canonical_json(payload), digest_json(payload), "pending", 0, self.clock(), None))
                self._event(conn, lease.task_id, "work.reviewed", {"terminal": "reviewed",
                    "detached": True, "integrated": False}, attempt_id=lease.attempt_id)
            if not accepted:
                self._retry_or_block(conn, task, "inconclusive" if observed.review.verdict == "cancelled"
                    else "unknown" if observed.review.verdict == "inconclusive" else observed.review.verdict,
                    None, observed.review.reason or "program.nonpass")
                conn.execute("UPDATE attempts SET active=0,status='blocked' WHERE attempt_id=?", (lease.attempt_id,))
                conn.execute("UPDATE tasks SET active_attempt_id=NULL,lease_epoch=0,run_id=NULL,run_epoch=NULL "
                             "WHERE task_id=? AND active_attempt_id=?", (lease.task_id, lease.attempt_id))
            if accepted:
                admission._owner.consume_admission(admission, observed)
        # The audited row and parent terminal/outbox commit are one admission
        # critical section: shared admission fence before parent transaction.
        # Other NextGenStore instances use the identical fence for every append,
        # including low-level review_reserved writers. A post-check reservation
        # therefore cannot commit between the final bound and this commit.
        with self.program().review_admission():
            self.program().append(lease, "reviewed", observed.review, fence=self.checkpoint)
            self._execute(finish, write=True)

    def fail_generation_review(self, lease: AttemptLease, reason: str, *, fingerprint=None) -> None:
        """An adapter/transport failure has no result that can be presented as a verdict."""
        if not isinstance(reason, str) or not reason or len(reason) > 160:
            raise StoreError("program:review_failure_reason")
        def fail(conn):
            self._fence_attempt(conn, lease)
            attempt = self._typed_attempt(conn, lease.attempt_id)
            task = self._typed_task(conn, lease.task_id)
            candidate = self._candidate_pending(conn, task, attempt)
            if candidate is None or task.status is not TaskStatus.REVIEW_WAIT:
                raise StoreError("program:review_candidate_mismatch")
            diagnostic = {"schema_version": 1, "candidate_ref": candidate.to_dict(),
                          "verdict": "inconclusive", "reason": reason,
                          "detail": "adapter-result-unavailable-or-invalid"}
            self.program(lease).append(lease, "nonpass", diagnostic)
            # A failed adapter has no verdict to leave pending. The immutable
            # sidecar candidate remains reviewable evidence, not a live phase.
            conn.execute("UPDATE attempts SET review_json=NULL,pending_json=NULL "
                         "WHERE attempt_id=? AND active=1", (lease.attempt_id,))
            self._retry_or_block(conn, task, "unknown", fingerprint, reason)
        # Admission precedes the parent mutex, including failure/non-pass paths.
        try:
            with self.program().review_admission():
                self._execute(fail, write=True)
        except WorkError as exc:
            raise self._review_admission_error(exc) from exc

    def _generation_processes(self, lease: AttemptLease):
        return self._generation_execution(lease).processes

    def _reopen_review(self, lease: AttemptLease, review: Any, *, admission=None, intent=None):
        from .nextgen_program_adapter import _ParentReviewPipeline
        from .nextgen_program_store import read_composition_file
        from .nextgen_review_artifact import ReviewArtifact
        from .nextgen_review_models import PipelineResult, read_result
        try:
            root = (self.directory / "composition").resolve(strict=True)
            review_root = root / "review"
            path = Path(review.result_path)
            spec = review.pipeline_spec(review_root)
            expected = spec.state_root / spec.request_id / (spec.request_id + ".json")
            if not path.is_absolute() or path != expected:
                raise StoreError("program:unowned_review_result")
            try:
                relative = path.relative_to(root)
            except ValueError as exc:
                raise StoreError("program:unowned_review_result") from exc
            raw, _digest, _info = read_composition_file(root, relative)
            if hashlib.sha256(raw.rstrip(b"\n")).hexdigest() != review.result_sha256 \
                    or canonical_json(load_json_object(raw)).encode() != raw.rstrip(b"\n"):
                raise StoreError("program:review_result_digest")
            artifact_path = Path(review.candidate.artifact_path)
            try:
                artifact_relative = artifact_path.relative_to(root)
            except ValueError as exc:
                raise StoreError("program:unowned_artifact") from exc
            raw_artifact, _digest, _info = read_composition_file(root, artifact_relative)
            artifact = ReviewArtifact(artifact_path)
            view = artifact.validated_read()
            if hashlib.sha256(raw_artifact.rstrip(b"\n")).hexdigest() != review.artifact_sha256 \
                    or view.candidate.candidate_sha != review.reviewed_candidate_sha \
                    or view.input_sha256 != review.candidate.input_sha256:
                raise StoreError("program:review_artifact_binding")
            bounded_result = PipelineResult.parse(load_json_object(raw), artifact=artifact)
            result = read_result(path, artifact)
            if result != bounded_result or result.artifact_ref != str(artifact.path):
                raise StoreError("program:review_result_identity")
            if read_composition_file(root, relative)[0] != raw:
                raise StoreError("program:review_result_changed")
            pipeline = _ParentReviewPipeline(lambda _call: None)
            if review.verdict == "accepted":
                if admission is None or intent is None:
                    raise StoreError("program:parent_admission_required")
                from .nextgen_program_adapter import NextGenProgramAdapter
                from .review_pipeline import _review_spec_binding
                if type(admission._owner) is not NextGenProgramAdapter:
                    raise StoreError("program:parent_admission_mismatch")
                expected_spec = admission._owner.composition_spec(
                    intent, spec.request_id, spec.parent_correlation_id, review_root)
                if review.review_spec != _review_spec_binding(expected_spec):
                    raise StoreError("program:untrusted_verification_spec")
                # Ignore receipt-supplied executable paths. The command the
                # fresh trusted gate runs comes only from the accepted intent.
                spec = expected_spec
                proof = pipeline._read_verification_proof(result.attempts[-1], view, spec)
                if not proof["outcomes"] or result.status != "accepted":
                    raise StoreError("program:missing_verification_evidence")
                # Only the already reconstructed spec and derived paths reach
                # this trusted fresh check; a disk receipt grants no authority.
                fresh = pipeline.require_accepted(spec, path, artifact)
                if fresh != result:
                    raise StoreError("program:fresh_verification_mismatch")
                if pipeline._read_verification_proof(result.attempts[-1], view, spec) != proof:
                    raise StoreError("program:verification_receipt_changed")
            else:
                # Negative replay is evidence only. It cannot grant admission or
                # synthesize a positive fallback from an old accepted file.
                resumed = pipeline.resume(spec, artifact)
                if resumed != result:
                    raise StoreError("program:review_replay_mismatch")
            if result.candidate_sha != review.reviewed_candidate_sha:
                raise StoreError("program:review_candidate")
            if review.verdict == "accepted" and (not result.attempts or not any(
                    item.technical.session_id == review.technical_session_id
                    and item.client.session_id == review.client_session_id
                    and item.technical.session_id != item.client.session_id
                    for item in result.attempts)):
                raise StoreError("program:review_session_claims")
            if review.verdict != "accepted" and result.status != review.verdict \
                    and not (review.verdict == "inconclusive" and result.status in {"cancelled", "blocked_owner"}):
                raise StoreError("program:review_nonpass")
            return result, spec, view
        except (OSError, ValueError, TypeError, KeyError, WorkError) as exc:
            if isinstance(exc, StoreError):
                raise
            raise StoreError("program:review_reopen_failed") from exc

    def observe_execution(self, lease: AttemptLease, result: ExecutionResult, *,
                          before: Mapping[str, str | None], current: Mapping) -> None:
        def finish(conn):
            attempt = self._fence_attempt(conn, lease)
            if result.to_dict().get("run_id") != lease.run_id or result.lease_epoch != lease.epoch or result.attempt_id != lease.attempt_id:
                raise StoreError("execution:result_fencing")
            intent = WorkIntent.from_dict(load_json_object(attempt.intent_json))
            if result.steps_used > intent.budget.steps or result.cycles_used > intent.budget.cycles:
                raise StoreError("execution:budget_exceeded")
            if result.status == "candidate_ready":
                self._verify_evidence(attempt, result.evidence, before, current)
                task = self._typed_task(conn, intent.task_id)
                candidate_digest = __import__('hashlib').sha256(canonical_json(result.evidence.to_dict()).encode()).hexdigest()
                conn.execute("UPDATE attempts SET status='whole_body_review',result_json=?,ended_wall_seconds=?,phase='whole_body_review'," \
                             "steps_used=?,cycles_used=? WHERE attempt_id=?", (
                    dump(result), self.clock(), result.steps_used, result.cycles_used, lease.attempt_id))
                conn.execute("UPDATE tasks SET status='review_wait',wait_kind='review',reason=NULL,candidate_digest=?," \
                             "updated_wall_seconds=?,revision=revision+1 WHERE task_id=?", ("sha256:" + candidate_digest, self.clock(), task.task_id))
                self._event(conn, task.task_id, "work.candidate_ready", {"candidate": "sha256:" + candidate_digest}, attempt_id=lease.attempt_id)
            else:
                self._retry_or_block(conn, self._typed_task(conn, intent.task_id), result.status, result.failure_fingerprint,
                                     result.reason or result.status, result)
        self._execute(finish, write=True)

    def _verify_evidence(self, attempt: AttemptRecord, evidence: ProcessEvidence | None,
                         before: Mapping[str, str | None], current: Mapping):
        intent = WorkIntent.from_dict(load_json_object(attempt.intent_json))
        if evidence is None or not evidence.waiter_observed_exit or evidence.exit_code != 0:
            raise StoreError("evidence:real_process_exit_required")
        if evidence.ended_monotonic < 0 or evidence.started_monotonic < 0:
            raise StoreError("evidence:invalid_monotonic")
        elapsed = evidence.ended_monotonic - evidence.started_monotonic
        if elapsed < 0 or elapsed > intent.budget.seconds:
            raise StoreError("evidence:seconds_budget")
        if self.clock() < evidence.started_wall_seconds - 1 or self.clock() > evidence.ended_wall_seconds + 1:
            raise StoreError("evidence:wall_window")
        if evidence.ended_wall_seconds - evidence.started_wall_seconds > intent.budget.seconds:
            raise StoreError("evidence:wall_seconds_budget")
        if evidence.identity.pid == os.getpid():
            raise StoreError("evidence:former_process_required")
        observed = {}
        if tuple(before) != intent.evidence_paths or tuple(current) != intent.evidence_paths:
            raise StoreError("evidence:path_not_granted")
        if len(evidence.edits) != len(intent.evidence_paths) or {
                effect.path for effect in evidence.edits} != set(intent.evidence_paths):
            raise StoreError("evidence:incomplete_effects")
        for effect in evidence.edits:
            if effect.path not in intent.evidence_paths:
                raise StoreError("evidence:path_not_granted")
            if before.get(effect.path) != effect.before_sha256:
                raise StoreError("evidence:stale_before_snapshot")
            current_effect = current.get(effect.path)
            if current_effect is None:
                raise StoreError("evidence:missing_current_observation")
            observed_hash, observed_bytes, mode, current_nlink = current_effect
            if observed_hash == effect.before_sha256 or observed_hash != effect.after_sha256 or observed_bytes != effect.after_bytes:
                raise StoreError("evidence:current_mismatch")
            if current_nlink != 1:
                raise StoreError("evidence:unsafe_effect")
            observed[effect.path] = observed_hash
        if any(observed.get(path) == before[path] for path in intent.evidence_paths):
            raise StoreError("evidence:no_effect")
        # Parent's git/worktree validation also sees this effect; this is not an edit manifest alone.
        if evidence.identity.pid < 1:
            raise StoreError("evidence:worker_identity")

    def _orphan_generation_candidate(self, conn, task: TaskRecord, attempt: AttemptRecord) -> bool:
        """Detect a candidate sidecar without the exact bound review_wait parent."""
        composition = self.directory / "composition"
        try:
            os.lstat(composition / "state.sqlite3")
            present = True
        except FileNotFoundError:
            present = False
        except OSError:
            present = True
        if not present:
            return False
        lease = AttemptLease(task.task_id, attempt.attempt_id, attempt.lease_epoch,
                             attempt.run_id, attempt.run_epoch, attempt.task_revision)
        history = self.program().records(lease)
        candidates = [item for item in history if item["kind"] == "candidate"]
        if not candidates:
            return False
        if len(candidates) != 1 or any(item["kind"] == "nonpass" for item in history):
            raise StoreError("program:candidate_unadmitted_conflict")
        from .nextgen_program_store import GenerationExecution
        execution = GenerationExecution.from_dict(candidates[0]["record"])
        pending = (self._candidate_pending(conn, task, attempt)
                   if task.status is TaskStatus.REVIEW_WAIT else None)
        if pending is not None and task.status is TaskStatus.REVIEW_WAIT \
                and pending == execution.candidate \
                and task.candidate_digest == pending.candidate_digest:
            return False
        return True

    def _interrupt_attempt(self, conn, task: TaskRecord, reason: str) -> None:
        """Fence an attempt without erasing its observed candidate."""
        row = conn.execute("SELECT * FROM attempts WHERE attempt_id=? AND active=1", (task.active_attempt_id,)).fetchone()
        if row is None:
            conn.execute("UPDATE tasks SET active_attempt_id=NULL,run_id=NULL,run_epoch=NULL,status='queued',reason=? WHERE task_id=?",
                         (reason, task.task_id))
            return
        attempt = self.attempt_from_row(row)
        if self._orphan_generation_candidate(conn, task, attempt):
            conn.execute("UPDATE attempts SET active=0,status='blocked',pending_json=NULL,review_json=NULL "
                         "WHERE attempt_id=?", (attempt.attempt_id,))
            conn.execute("UPDATE tasks SET candidate_digest=NULL WHERE task_id=?", (task.task_id,))
            self._block_without_process(conn, None, task, "recovery.candidate_unadmitted")
            return
        count = self._bounded(row["resume_count"])
        if count >= task.intent.retry.max_attempts * 2 + 1 or not self._remaining(conn, task):
            conn.execute("UPDATE attempts SET active=0,status='blocked' WHERE attempt_id=?", (row["attempt_id"],))
            self._block_without_process(conn, None, task, "recovery.resume_limit")
            return
        conn.execute("UPDATE attempts SET resume_count=? WHERE attempt_id=?", (count + 1, row["attempt_id"]))
        if task.status is TaskStatus.REVIEW_WAIT:
            # A recovered candidate must be re-read and independently reviewed. Never rerun
            # its tool, never rewrite its result, and never infer success from its process exit.
            conn.execute("UPDATE attempts SET active=1,status='whole_body_review',phase='whole_body_review' WHERE attempt_id=?",
                         (row["attempt_id"],))
            conn.execute("UPDATE tasks SET run_id=NULL,run_epoch=NULL,status='review_wait',wait_kind='review',"
                         "reason=?,revision=revision+1 WHERE task_id=?", (reason, task.task_id))
            self._event(conn, task.task_id, "recovery.candidate_review", {"candidate": task.candidate_digest},
                        attempt_id=task.active_attempt_id)
        else:
            self._event(conn, task.task_id, "recovery.interrupted", {"reason": "unknown_not_success"},
                        attempt_id=task.active_attempt_id)
            self._retry_or_block(conn, task, "unknown", None, reason)

    def _retry_or_block(self, conn, task: TaskRecord, status: str, fingerprint: str | None, reason: str, result=None):
        if not isinstance(reason, str) or not reason or len(reason) > 160:
            raise StoreError("execution:invalid_reason")
        if status not in ("repair_required", "verification_required", "inconclusive", "blocked_owner", "unknown"):
            raise StoreError("execution:status")
        last = task.repeated_fingerprint
        key = fingerprint or __import__('hashlib').sha256(reason.encode()).hexdigest()
        if not key.startswith("sha256:"):
            key = "sha256:" + key
        repeated = task.repeated_count + 1 if last == key else 1
        next_number = task.attempts + 1
        if repeated >= 3:
            state, next_wait, delay, reason = "blocked", "none", 0, "repeated-fingerprint"
        elif task.attempts >= task.intent.retry.max_attempts:
            state, next_wait, delay = "blocked", "none", 0
        else:
            state, next_wait, delay = "retry_wait", "backoff", task.intent.retry.delay(task.attempts)
        conn.execute("UPDATE attempts SET active=0,status=?,result_json=?,ended_wall_seconds=?,phase=CASE WHEN ?='retry_wait' THEN 'repair' ELSE 'waiting_owner' END," \
                     "steps_used=?,cycles_used=? WHERE task_id=? AND active=1", (
            "rejected" if state == "retry_wait" else "blocked", dump(result) if result is not None else None,
            self.clock(), state, result.steps_used if result is not None else 0,
            result.cycles_used if result is not None else 0, task.task_id))
        conn.execute("UPDATE tasks SET status=?,wait_kind=?,not_before_wall_seconds=?,active_attempt_id=NULL,lease_epoch=0," \
                     "run_id=NULL,run_epoch=NULL,reason=?,repeated_fingerprint=?,repeated_count=?," \
                     "updated_wall_seconds=?,revision=revision+1 WHERE task_id=?", (
            state, next_wait, self.clock() + delay, reason, key, repeated, self.clock(), task.task_id))
        self._event(conn, task.task_id, "task.backoff" if state == "retry_wait" else "task.blocked",
                    {"reason": reason, "fingerprint": key, "seconds": delay})

    # Unknown program outcomes carry only a short typed reason.
    def fail_program(self, lease: AttemptLease, reason: str) -> None:
        def fail(conn):
            self._fence_attempt(conn, lease)
            task = self._typed_task(conn, lease.task_id)
            if not isinstance(reason, str) or not reason or len(reason) > 160:
                reason = "program.unknown"
            self._event(conn, task.task_id, "recovery.interrupted", {"reason": "program_unknown_not_success"},
                        attempt_id=lease.attempt_id)
            self._retry_or_block(conn, task, "unknown", None, reason)
        self._execute(fail, write=True)

    def observe_tail(self, lease: AttemptLease, current: Mapping) -> str:
        """Freshly re-read the complete evidence chain before independent acceptance."""
        def observe(conn):
            attempt = self._fence_attempt(conn, lease)
            task = self._typed_task(conn, lease.task_id)
            if (task.status is not TaskStatus.REVIEW_WAIT or not task.active_attempt_id == lease.attempt_id
                    or not attempt.result_json or not attempt.before_json):
                raise StoreError("tail:no_candidate")
            result = ExecutionResult.from_dict(load_json_object(attempt.result_json))
            if result.status != "candidate_ready" or result.evidence is None:
                raise StoreError("tail:invalid_result")
            for value, key in zip(current.values(), ("digest", "size", "mode", "nlink")):
                if not isinstance(value, tuple) or len(value) != 4:
                    raise StoreError("tail:invalid_observation")
                if (not isinstance(value[0], str) or type(value[1]) is not int
                        or type(value[2]) is not int or type(value[3]) is not int):
                    raise StoreError("tail:invalid_observation")
            start, started = self.monotonic(), self.clock()
            fresh = ProcessEvidence(result.evidence.identity, result.evidence.argv_sha256,
                started, self.clock(), start, self.monotonic(), 0, True, result.evidence.edits)
            self._verify_evidence(attempt, fresh, load_json_object(attempt.before_json), current)
            observations = {}
            for effect in result.evidence.edits:
                value = current.get(effect.path)
                if not isinstance(value, tuple) or len(value) != 4:
                    raise StoreError("tail:path_binding")
                observations[effect.path] = value[0]
            if set(observations) != {effect.path for effect in result.evidence.edits}:
                raise StoreError("tail:path_binding")
            witness = evidence_tail_digest(lease.attempt_id, task.candidate_digest, observations)
            saved = canonical_json({"attempt_id": lease.attempt_id, "candidate_digest": task.candidate_digest,
                                   "tail_sha256": witness, "observations": observations})
            conn.execute("UPDATE attempts SET pending_json=? WHERE attempt_id=? AND active=1", (saved, lease.attempt_id))
            return witness
        return self._execute(observe, write=True)

    def record_review(self, lease: AttemptLease, verdict: ReviewVerdict, *, tail_sha256: str,
                      whole_body_sha256: str) -> None:
        def review(conn):
            attempt = self._fence_attempt(conn, lease)
            task = self._typed_task(conn, lease.task_id)
            if task.status is not TaskStatus.REVIEW_WAIT or not task.candidate_digest or attempt.result_json is None:
                raise StoreError("review:no_candidate")
            tail_row = conn.execute("SELECT pending_json FROM attempts WHERE attempt_id=? AND active=1",
                                    (lease.attempt_id,)).fetchone()
            if tail_row is None or tail_row[0] is None:
                raise StoreError("review:fresh_tail_required")
            tail = load_json_object(tail_row[0])
            if set(tail) != {"attempt_id", "candidate_digest", "tail_sha256", "observations"}:
                raise StoreError("review:tail_witness")
            if tail["attempt_id"] != lease.attempt_id or tail["candidate_digest"] != task.candidate_digest:
                raise StoreError("review:tail_lineage")
            if task.candidate_digest != verdict.reviewed_candidate_digest:
                raise StoreError("review:candidate_mismatch")
            if verdict.tail_sha256 != tail["tail_sha256"] or verdict.tail_sha256 != tail_sha256:
                raise StoreError("review:unverified_tail")
            if whole_body_sha256.removeprefix("sha256:") != verdict.whole_body_sha256.removeprefix("sha256:"):
                raise StoreError("review:unverified_body")
            if verdict.status in ("accepted", "repair_required", "verification_required"):
                if verdict.reviewer_id == task.intent.owner_id or not verdict.provider_identity.strip():
                    raise StoreError("review:independence")
            conn.execute("UPDATE attempts SET review_json=?,pending_json=NULL,phase='tail_rereview' WHERE attempt_id=?", (dump(verdict), lease.attempt_id))
            if verdict.status == "accepted":
                # A supervisor candidate is reviewed, never implicitly integrated or deployed.
                conn.execute("UPDATE attempts SET active=0,status='reviewed',phase='next' WHERE attempt_id=?", (lease.attempt_id,))
                conn.execute("UPDATE tasks SET status='reviewed',active_attempt_id=NULL,lease_epoch=0,wait_kind='integration'," \
                             "run_id=NULL,run_epoch=NULL,reason=NULL,updated_wall_seconds=?,revision=revision+1 WHERE task_id=?", (
                    self.clock(), lease.task_id))
                self._enqueue(conn, lease.task_id, lease.attempt_id, "candidate", {
                    "task_id": lease.task_id, "attempt_id": lease.attempt_id,
                    "status": "reviewed", "candidate_digest": task.candidate_digest,
                    "fixture": task.intent.fixture, "integration": "pending-separate-integrator",})
                self._event(conn, lease.task_id, "work.reviewed", {"terminal": "reviewed", "integrated": False}, attempt_id=lease.attempt_id)
            else:
                self._retry_or_block(conn, task, verdict.status, None, verdict.reason or "review." + verdict.status)
            conn.execute("UPDATE attempts SET review_json=? WHERE attempt_id=?", (dump(verdict), lease.attempt_id))
        self._execute(review, write=True)

    def _enqueue(self, conn, task_id, attempt_id, kind, payload) -> OutboxDelivery:
        from .nextgen_work import digest_json
        delivery_id = kind + ":" + attempt_id
        item = OutboxDelivery(delivery_id, task_id, attempt_id, kind, payload, digest_json(payload),
                              "pending", 0, self.clock(), None)
        row = conn.execute("SELECT * FROM outbox WHERE delivery_id=?", (delivery_id,)).fetchone()
        if row is not None:
            if row["payload_digest"] != item.payload_digest:
                raise StoreError("outbox:key_reuse")
            return _outbox_row(row)
        conn.execute("INSERT INTO outbox VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
            item.delivery_id, "nextgen:" + delivery_id, item.task_id, item.attempt_id, item.kind,
            canonical_json(payload), item.payload_digest, item.status,item.send_attempts, item.not_before_wall_seconds, item.reason))
        self._event(conn, task_id, "outbox.enqueued", {"id": item.delivery_id}, attempt_id=attempt_id)
        return item

    def begin_delivery(self, delivery_id: str, *, threshold=32) -> OutboxDelivery:
        """Durably reserve one send; a crash in ``sending`` is not an ACK."""
        if type(threshold) is not int or not 1 <= threshold <= 32:
            raise StoreError("outbox:threshold")
        def begin(conn):
            row = conn.execute("SELECT * FROM outbox WHERE delivery_id=?", (delivery_id,)).fetchone()
            if row is None:
                raise StoreError("outbox:not_found")
            item = _outbox_row(row)
            if item.status == "sending":
                raise StoreError("outbox:in_flight_recovery_required")
            if item.status not in ("pending", "unknown"):
                raise StoreError("outbox:not_pending")
            if self.clock() < item.not_before_wall_seconds:
                raise StoreError("outbox:not_ready")
            if item.send_attempts >= threshold:
                self._event(conn, item.task_id, "outbox.backpressure",
                            {"id": delivery_id, "send_attempts": item.send_attempts,
                             "threshold": threshold}, attempt_id=item.attempt_id)
                return None
            changed = conn.execute("UPDATE outbox SET status='sending',send_attempts=send_attempts+1,"
                                   "not_before_wall_seconds=0,reason=NULL WHERE delivery_id=? "
                                   "AND send_attempts=? AND status=?", (delivery_id, item.send_attempts, item.status))
            if changed.rowcount != 1:
                raise StoreError("outbox:send_fencing")
            self._event(conn, item.task_id, "outbox.sending", {"id": delivery_id,
                        "send_attempt": item.send_attempts + 1}, attempt_id=item.attempt_id)
            return _outbox_row(conn.execute("SELECT * FROM outbox WHERE delivery_id=?", (delivery_id,)).fetchone())
        result = self._execute(begin, write=True)
        if result is None:
            raise StoreError("outbox:backpressure")
        return result

    def observe_delivery(self, delivery_id: str, outcome: str, *, reason: str | None=None,
                         threshold=32, backoff_seconds=1.0) -> OutboxDelivery:
        if type(threshold) is not int or not 1 <= threshold <= 32:
            raise StoreError("outbox:threshold")
        if type(backoff_seconds) not in (int, float) or not 0 <= backoff_seconds <= 3600:
            raise StoreError("outbox:backoff")
        if outcome not in ("acknowledged", "unknown", "duplicate_skip"):
            raise StoreError("outbox:unknown_not_success")
        def observe(conn):
            row = conn.execute("SELECT * FROM outbox WHERE delivery_id=?", (delivery_id,)).fetchone()
            if row is None:
                raise StoreError("outbox:not_found")
            before = _outbox_row(row)
            if before.status in ("sent", "dead_letter"):
                if outcome != "duplicate_skip":
                    raise StoreError("outbox:already_settled")
                return before
            # Correlating a real recipient ACK resolves UNKNOWN without a resend.
            reconciled_ack = before.status == "unknown" and outcome == "acknowledged"
            if before.status != "sending" and not reconciled_ack:
                raise StoreError("outbox:not_sending")
            attempts = row["send_attempts"]
            status = "sent" if outcome == "acknowledged" else "unknown"
            if attempts >= threshold and status == "unknown":
                status = "dead_letter"
                conn.execute("UPDATE tasks SET status='blocked',reason='outbox.unknown_threshold',"
                             "active_attempt_id=NULL,lease_epoch=0 WHERE task_id=? AND active_attempt_id IS NULL", (before.task_id,))
            delay = 0.0 if status == "sent" else min(60.0, float(backoff_seconds) * (2 ** min(attempts - 1, 8)))
            conn.execute("UPDATE outbox SET status=?,not_before_wall_seconds=?,reason=? "
                         "WHERE delivery_id=? AND send_attempts=? AND status=?", (
                status, self.clock() + delay, reason or ("sent" if status == "sent" else outcome),
                delivery_id, row["send_attempts"], before.status))
            if conn.execute("SELECT changes()").fetchone()[0] != 1:
                raise StoreError("outbox:observation_fencing")
            payload = {"id": delivery_id, "reconciled": reconciled_ack}
            if status == "dead_letter":
                payload.update({"send_attempts": attempts, "threshold": threshold})
            self._event(conn, before.task_id, "outbox." + status, payload, attempt_id=before.attempt_id)
            return _outbox_row(conn.execute("SELECT * FROM outbox WHERE delivery_id=?", (delivery_id,)).fetchone())
        return self._execute(observe, write=True)

    def _program_control(self, conn, row, action: str, command_id: str | None, *, run_update=True):
        if command_id is None:
            raise StoreError("control:command_id_required")
        if row["control_command_id"] == command_id:
            if row["control_action"] != action:
                raise StoreError("control:command_id_reuse")
            return
        if action in ("resume", "pause", "recover") and row["status"] == "recovered":
            raise StoreError("control:stop_not_ordinary_resume")
        if action in ("resume", "pause") and row["status"] == "stopped":
            raise StoreError("control:stop_not_ordinary_resume")
        if action in ("recover",) and row["status"] not in ("stopped", "paused"):
            raise StoreError("control:recover_only_stop")
        if action == "stop":
            status = "stopped"
        elif action == "pause":
            if row["status"] == "paused":
                raise StoreError("control:already_paused")
            status = "paused"
        elif action in ("recover", "resume"):
            allowed = row["status"] in ("stopped", "paused") if action == "recover" else row["status"] == "paused"
            if not allowed:
                raise StoreError("control:ordinary_resume_only_pause")
            status = "active"
        else:
            raise StoreError("control:action")
        # Epoch increments fence all attempts. Retrying with the same command id is safe.
        # Read bound rows before interrupting the attempts they reference.
        active_tasks = [self.task_from_row(conn, task_row) for task_row in
                        conn.execute("SELECT * FROM tasks WHERE active_attempt_id IS NOT NULL").fetchall()]
        if run_update:
            conn.execute("UPDATE runs SET epoch=epoch+1,status='stopped',expires=0 WHERE singleton=1")
        if run_update:
            for task in active_tasks:
                self._interrupt_attempt(conn, task, "control.interrupted")
        conn.execute("UPDATE programs SET status=?,control_command_id=?,control_action=?,revision=revision+1 WHERE singleton=1", (
            status, command_id, action))
        self._event(conn, None, "control." + action, {"command_id": command_id})

    def control(self, program_id: str, action: str, *, command_id: str | None=None):
        def transaction(conn):
            program = self._require_program(conn, program_id, status=None)
            self._program_control(conn, program, action, command_id)
        return self._execute(transaction, write=True)

    def pause_owner(self, owner_id: str, *, command_id: str | None = None):
        if command_id is None:
            raise StoreError("control:command_id_required")
        def pause(conn):
            row = conn.execute("SELECT * FROM owners WHERE owner_id=?", (owner_id,)).fetchone()
            if row is None:
                raise StoreError("owner:not_found")
            if row["command_id"] == command_id and row["command_action"] != "pause":
                raise StoreError("control:command_id_reuse")
            if row["status"] == "paused":
                return
            tasks = [self.task_from_row(conn, task_row) for task_row in conn.execute(
                "SELECT * FROM tasks WHERE status IN ('running','queued','retry_wait','review_wait','paused')")]
            owned_tasks = [item for item in tasks if item.intent.owner_id == owner_id]
            active_owned = [item for item in owned_tasks if item.active_attempt_id is not None]
            # Read lineage before fencing. Pause has no authority over a
            # different owner's queued/reviewed/terminal records.
            conn.execute("UPDATE runs SET epoch=epoch+1,status='stopped',expires=0 "
                         "WHERE singleton=1 AND status='active' AND ?", (bool(active_owned),))
            for task in owned_tasks:
                for owned_row in conn.execute("SELECT * FROM tasks WHERE task_id=? AND active_attempt_id IS NOT NULL", (task.task_id,)).fetchall():
                    self._interrupt_attempt(conn, self.task_from_row(conn, owned_row), "control.owner_pause")
                conn.execute("UPDATE tasks SET status=CASE WHEN status='review_wait' THEN status ELSE 'paused' END,"
                    "active_attempt_id=CASE WHEN status='review_wait' THEN active_attempt_id ELSE NULL END,"
                    "run_id=NULL,run_epoch=NULL,"
                    "wait_kind=CASE WHEN status='review_wait' THEN wait_kind ELSE 'none' END,"
                    "not_before_wall_seconds=0,reason='owner.paused',revision=revision+1 WHERE task_id=?", (task.task_id,))
            conn.execute("UPDATE owners SET status='paused',command_id=?,command_action='pause' WHERE owner_id=?",
                         (command_id, owner_id))
            self._event(conn, None, "owner.paused", {"owner_id": owner_id})
        return self._execute(pause, write=True)

    def resume_owner(self, owner_id: str, *, command_id: str | None = None):
        if command_id is None:
            raise StoreError("control:command_id_required")
        def resume(conn):
            if self._program(conn)["status"] == "stopped":
                raise StoreError("control:stop_not_ordinary_resume")
            row = conn.execute("SELECT * FROM owners WHERE owner_id=?", (owner_id,)).fetchone()
            if row is None:
                raise StoreError("owner:not_found")
            if row["command_id"] == command_id:
                if row["command_action"] != "resume":
                    raise StoreError("control:command_id_reuse")
                return
            if row["status"] != "paused":
                raise StoreError("owner:not_paused")
            conn.execute("UPDATE owners SET status='active',command_id=?,command_action='resume' WHERE owner_id=?",
                         (command_id, owner_id))
            for task_row in conn.execute("SELECT * FROM tasks WHERE status='paused'").fetchall():
                task = self.task_from_row(conn, task_row)
                if task.intent.owner_id == owner_id:
                    conn.execute("UPDATE tasks SET status='queued',reason=NULL,wait_kind='none',"
                                 "not_before_wall_seconds=0,revision=revision+1 WHERE task_id=?", (task.task_id,))
            self._event(conn, None, "owner.resumed", {"owner_id": owner_id})
        return self._execute(resume, write=True)

    def recover(self, *, expected=None) -> list[str]:
        if expected is not None and (not isinstance(expected, tuple) or len(expected) != 2
                or not isinstance(expected[0], str) or not expected[0] or len(expected[0]) > 256
                or type(expected[1]) is not int or expected[1] < 0):
            raise StoreError("run:recovery_identity")
        def restart(conn):
            self._program(conn)
            row = conn.execute("SELECT * FROM runs").fetchone()
            if row is None or expected is not None and (row["run_id"], row["epoch"]) != expected:
                raise StoreError("run:stale_or_not_owned")
            if row["status"] == "active" and self.pid_alive(ProcessIdentity.from_dict(self._strict_object(row["owner_json"]))):
                raise StoreError("run:active")
            conn.execute("UPDATE runs SET status='stopped',expires=0,epoch=epoch+1 WHERE singleton=1")
            conn.execute("UPDATE outbox SET status='unknown',reason='outbox.restart_unknown' WHERE status='sending'")
            ids=[]
            for task_row in conn.execute("SELECT * FROM tasks WHERE active_attempt_id IS NOT NULL").fetchall():
                task = self.task_from_row(conn, task_row)
                self._interrupt_attempt(conn, task, "recovery.interrupted")
                ids.append(task.task_id)
            self._event(conn, None, "recovery.completed", {"uncertain": ids, "attribution": "not_success"})
            return ids
        try:
            with self.program().review_admission():
                return self._execute(restart, write=True)
        except WorkError as exc:
            raise self._generation_program_error(exc) from exc

    def event_position(self) -> int:
        return self._execute(lambda conn: conn.execute("SELECT COALESCE(MAX(sequence),0) FROM events").fetchone()[0])

    def events(self, after=0, limit=100) -> list[dict]:
        def read(conn):
            if type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 1000:
                raise StoreError("events:invalid_range")
            return [dict(row, payload=load_json_object(row["payload_json"])) for row in conn.execute(
                "SELECT sequence,program_id,epoch,task_id,attempt_id,kind,payload_json FROM events WHERE sequence>? ORDER BY sequence LIMIT ?", (after, limit))]
        return self._execute(read)

    def changes(self, after=0, timeout_seconds=15.0):
        """Subscribe before reading to avoid the event-gap wakeup race."""
        timeout = float(timeout_seconds)
        if timeout < 0 or timeout > 60:
            raise StoreError("wait:out_of_bounds")
        with self._changed:
            current = self.event_position()
            if current != after:
                return current
            self._changed.wait(timeout=timeout)
        return self.event_position()

    def inject_test_repeat(self, task_id: str, fingerprint: str):  # only deterministic fixture tests
        raise StoreError("test_hook_only:do_not_use_in_runtime")

    def close(self):
        # Exclude lazy construction for the entire close, not just the root
        # transition. Otherwise a newly published child can miss the snapshot.
        with self._lock:
            if self._closed:
                return
            if getattr(self, "_closing", False):
                raise StoreError("store:closing")
            self._closing = True
            program = getattr(self, "_program_store", None)
        try:
            # No parent mutex is held across admission, child close, or yield.
            # A busy sidecar leaves both roots live for a later retry.
            if program is not None:
                # A busy child must be rejected before close can mark it closed
                # and break the admission that still owns its lawful writer.
                # Keep the parent unlocked: admission may need the parent fence.
                with program._lock:
                    admission_active = program._admission_users > 0
                if admission_active:
                    raise StoreError("program:review_admission_fenced")
                try:
                    program.close()
                    with program._lock:
                        admission_active = program._closed and program._admission_users > 0
                    if admission_active:
                        raise StoreError("program:review_admission_fenced")
                except WorkError as exc:
                    raise self._review_admission_error(exc) from exc
            with self._lock:
                if program is not None:
                    # The composition root is owned and synchronously closed by
                    # its sidecar; the parent root remains open until it too is
                    # observably drained. No mutex is held across root.close().
                    program._root.close()
                self._root.close()
                # Publish removal and closed markers only after complete resource
                # cleanup, so any ordinary descriptor failure remains retryable.
                if program is not None:
                    self._program_store = None
                self._closed = True
                self._changed.notify_all()
        finally:
            # Every failure, including re-entrant/admission errors, makes close
            # retryable. Only this closer owns the closing state.
            with self._lock:
                self._closing = False
                self._changed.notify_all()
