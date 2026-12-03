"""Stage-three simulator, NOT an HTTP API, scheduler or deployable worker.

Uses swarmdeck WIRE DTO/enums (backend package must be available). Only the
explicit FakeRuntime below can execute; no model/key/network setup is performed.
State/receipts live in FakeTransport memory; never connect this to the stub API.
"""
from __future__ import annotations

import json
import math
import threading
import time
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from uuid import UUID

from pydantic import ValidationError

from swarmdeck.wire.c02_commands import CreateTaskPayload
from swarmdeck.wire.enums import LeaseState, RunStatus

from harness.config import Config, SessionConfig, WorkspaceConfig
from harness.loop import run_task
from harness.model import ModelReply
from harness.profile import ServerProfile


class WorkerError(ValueError):
    """Fail closed; errors contain no untrusted payload or paths."""


def _uuid(value: str) -> None:
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError):
        raise WorkerError("invalid identity") from None


@dataclass(frozen=True)
class Assignment:
    """Trusted fixture binding, not AgentBootstrap or a public request DTO."""
    owner_id: str
    server_id: str
    task_id: str
    run_id: str
    session_id: str
    lease_id: str
    attempt_no: int
    run_epoch: int
    expires_at: float
    task: CreateTaskPayload

    def __post_init__(self) -> None:
        for value in (self.owner_id, self.server_id, self.task_id, self.run_id,
                      self.session_id, self.lease_id):
            _uuid(value)
        for value in (self.attempt_no, self.run_epoch):
            if type(value) is not int or not 1 <= value <= 9_223_372_036_854_775_807:
                raise WorkerError("invalid attempt or epoch")
        if type(self.expires_at) not in (int, float) or not math.isfinite(self.expires_at):
            raise WorkerError("invalid expiry")
        if type(self.task) is not CreateTaskPayload:
            raise WorkerError("expected existing CreateTaskPayload")
        try:
            # model_construct and mutated lists must not bypass WIRE validation.
            CreateTaskPayload.model_validate(self.task.model_dump(mode="json"))
        except ValidationError:
            raise WorkerError("invalid WIRE task") from None
        # This fake runner does not implement backend role/capability mapping.
        from harness.subagent_registry import SubagentRegistry

        if self.task.role not in SubagentRegistry.server_roles() or self.task.input_artifact_ids or self.task.template_id:
            raise WorkerError("unsupported offline task scope")

    def signature(self) -> str:
        return json.dumps({**self.__dict__, "task": self.task.model_dump(mode="json")}, sort_keys=True)


@dataclass
class _Receipt:
    signature: str
    assignment: Assignment
    status: RunStatus = RunStatus.starting
    lease: LeaseState = LeaseState.active
    executing: bool = False
    children: set[str] = field(default_factory=set)
    events: list[dict] = field(default_factory=list)


class FakeTransport:
    """Thread-safe test receipts; a reconnect reuses this object, not a new DB."""
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.clock = clock
        self._lock = threading.RLock()
        self._runs: dict[str, _Receipt] = {}
        self._current: dict[tuple[str, str, str], str] = {}

    @staticmethod
    def _owner(a: Assignment, owner_id: str, server_id: str) -> None:
        if (a.owner_id, a.server_id) != (owner_id, server_id):
            raise WorkerError("owner or server mismatch")

    def _get(self, a: Assignment, owner_id: str, server_id: str, *, live: bool = False) -> _Receipt:
        self._owner(a, owner_id, server_id)
        r = self._runs.get(a.run_id)
        key = (owner_id, server_id, a.task_id)
        if r is None or self._current.get(key) != a.run_id or r.signature != a.signature():
            raise WorkerError("stale or conflicting assignment")
        if r.lease == LeaseState.active and a.expires_at <= self.clock():
            r.lease, r.status = LeaseState.expired, RunStatus.lost
        if live and (r.lease != LeaseState.active or r.status not in {RunStatus.running, RunStatus.stopping}):
            raise WorkerError("inactive lease")
        return r

    def claim(self, a: Assignment, *, owner_id: str, server_id: str) -> bool:
        with self._lock:
            self._owner(a, owner_id, server_id)
            a.__post_init__()  # revalidate nested DTOs immediately before execution
            if a.run_id in self._runs:
                self._get(a, owner_id, server_id)
                return False
            if a.expires_at <= self.clock():
                raise WorkerError("expired assignment")
            if any(r.assignment.lease_id == a.lease_id for r in self._runs.values()):
                raise WorkerError("lease reuse")
            key = (owner_id, server_id, a.task_id)
            previous = self._runs.get(self._current.get(key, ""))
            if previous:
                old = self._get(previous.assignment, owner_id, server_id)
                if (old.executing or old.children or old.status not in
                        {RunStatus.finished, RunStatus.failed, RunStatus.cancelled}):
                    raise WorkerError("reconciliation required")
                if a.run_epoch <= old.assignment.run_epoch or a.attempt_no <= old.assignment.attempt_no:
                    raise WorkerError("stale attempt")
            # Copy nested DTO lists; receipts must not follow caller mutation.
            stored = deepcopy(a)
            self._runs[a.run_id] = _Receipt(a.signature(), stored, RunStatus.running, executing=True)
            self._current[key] = a.run_id
            self._event(self._runs[a.run_id], "worker.started")
            return True

    @staticmethod
    def _event(r: _Receipt, kind: str, **fields: object) -> None:
        a = r.assignment
        r.events.append({"seq": len(r.events) + 1, "task_id": a.task_id,
                         "run_id": a.run_id, "session_id": a.session_id, "kind": kind, **fields})

    def lifecycle(self, a: Assignment, records: list[dict], *, owner_id: str, server_id: str) -> None:
        with self._lock:
            r = self._get(a, owner_id, server_id, live=True)
            for record in records:
                if record.get("kind") in {"agent_started", "report"}:
                    # Existing Session already redacts. No raw actions/arguments.
                    fields = {key: record[key] for key in
                              ("agent", "parent", "role", "depth", "partial", "stop_reason") if key in record}
                    self._event(r, record["kind"], **fields)

    def request_cancel(self, a: Assignment, *, owner_id: str, server_id: str) -> dict:
        with self._lock:
            r = self._get(a, owner_id, server_id)
            if r.status == RunStatus.stopping or r.status == RunStatus.cancelled:
                return self.snapshot(a, owner_id=owner_id, server_id=server_id)
            if r.status != RunStatus.running or r.lease != LeaseState.active:
                raise WorkerError("cancel requires reconciliation")
            r.status = RunStatus.stopping
            self._event(r, "worker.cancel_requested")
            return self.snapshot(a, owner_id=owner_id, server_id=server_id)

    def inventory(self, a: Assignment, children: set[str], *, owner_id: str, server_id: str) -> None:
        """Trusted fake inventory only; not an HTTP acknowledgement body."""
        with self._lock:
            r = self._get(a, owner_id, server_id, live=True)
            r.children = set(children)

    def exited(self, a: Assignment, *, owner_id: str, server_id: str) -> None:
        with self._lock:
            # Exit still records quiescence when expired; it does not turn lost into success.
            self._get(a, owner_id, server_id).executing = False

    def cancel_ack(self, a: Assignment, *, owner_id: str, server_id: str) -> None:
        with self._lock:
            r = self._get(a, owner_id, server_id)
            if r.status == RunStatus.cancelled:
                return
            if r.status != RunStatus.stopping or r.lease != LeaseState.active or r.executing or r.children:
                raise WorkerError("stop not confirmed")
            r.status, r.lease = RunStatus.cancelled, LeaseState.revoked
            self._event(r, "worker.cancel_ack")

    def complete(self, a: Assignment, *, success: bool, owner_id: str, server_id: str) -> None:
        with self._lock:
            r = self._get(a, owner_id, server_id, live=True)
            if r.status != RunStatus.running or r.executing or r.children:
                raise WorkerError("completion not confirmed")
            r.status = RunStatus.finished if success else RunStatus.failed
            r.lease = LeaseState.revoked
            self._event(r, "worker.finished" if success else "worker.failed")

    def snapshot(self, a: Assignment, *, owner_id: str, server_id: str) -> dict:
        with self._lock:
            r = self._get(a, owner_id, server_id)
            return {"run_status": r.status.value, "lease_state": r.lease.value,
                    "executing": r.executing, "pending_children": sorted(r.children),
                    "mode": "offline fake worker"}

    def events(self, a: Assignment, *, owner_id: str, server_id: str, since_seq: int = 0) -> list[dict]:
        with self._lock:
            r = self._get(a, owner_id, server_id)
            if type(since_seq) is not int or since_seq < 0 or since_seq > len(r.events):
                raise WorkerError("invalid cursor")
            return deepcopy(r.events[since_seq:])


def _dedicated(path: Path) -> Path:
    if not path.is_absolute() or ".." in path.parts or len(path.parts) < 3:
        raise WorkerError("dedicated absolute server path required; no local fallback")
    for component in (*reversed(path.parents), path):
        if component.is_symlink():
            raise WorkerError("server symlink boundary")
    return path


class FakeRuntime:
    """Only deterministic synthetic spawn/write/finish actions; no external deps.

    Optional gate is a local test synchronization primitive, not a remote operation.
    All child loops finish before run_task returns (existing wait_children).
    """
    def __init__(self, gate: threading.Event | None = None) -> None:
        self.gate = gate
        self.calls = 0
        self.configs: list[Config] = []

    def run(self, cfg: Config, a: Assignment):
        from harness.loop import Deps

        outer = self

        class Model:
            def complete(self, messages):
                if outer.gate is not None:
                    if not outer.gate.wait(timeout=5):
                        raise WorkerError("offline gate timeout")
                count = sum(m["role"] == "assistant" for m in messages)
                if "ролью lead" in messages[0]["content"]:
                    actions = [("spawn", {"role": "coder", "goal": "synthetic child"}),
                               ("wait_children", {}), ("finish", {"summary": "synthetic parent"})]
                else:
                    actions = [("write", {"path": "offline-result.txt", "content": "synthetic"}),
                               ("finish", {"summary": "synthetic child"})]
                name, params = actions[count]
                return ModelReply(json.dumps({"action": name, "params": params}))

        self.calls += 1
        self.configs.append(cfg)
        return run_task(cfg, Deps(model=Model(), out=lambda _: None, approval_mode="careful"), a.task.goal, a.session_id)


class OfflineWorker:
    def __init__(self, transport: FakeTransport, profile: ServerProfile, runtime: FakeRuntime,
                 *, limits_config: Config | None = None) -> None:
        if type(transport) is not FakeTransport or type(runtime) is not FakeRuntime:
            raise WorkerError("only offline fake transport/runtime allowed")
        self.transport, self.profile, self.runtime = transport, profile, runtime
        self.limits = (limits_config or Config()).limits

    def execute(self, a: Assignment) -> dict:
        t, p = self.transport, self.profile
        auth = {"owner_id": p.owner_id, "server_id": p.server_id}
        t._owner(a, **auth)  # before files, receipt lookup or runtime setup
        base = _dedicated(Path(p.workspace))
        work = _dedicated(base / "workspaces" / a.owner_id / a.task_id / a.run_id)
        sessions = _dedicated(base / "sessions" / a.owner_id / a.task_id / a.run_id)
        cfg = Config(limits=self.limits, workspace=WorkspaceConfig(str(work)),
                     session=SessionConfig(str(sessions)))
        if not t.claim(a, **auth):
            return t.snapshot(a, **auth)
        success = False
        try:
            report = self.runtime.run(cfg, a)
            success = report.exit_code == 0
            path = sessions / a.session_id / "session.jsonl"
            t.lifecycle(a, [json.loads(line) for line in path.read_text().splitlines()], **auth)
        finally:
            t.exited(a, **auth)
            state = t.snapshot(a, **auth)
            if state["run_status"] == RunStatus.stopping:
                t.cancel_ack(a, **auth)
            elif state["run_status"] == RunStatus.running:
                t.complete(a, success=success, **auth)
        return t.snapshot(a, **auth)
