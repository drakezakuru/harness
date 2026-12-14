"""Offline-only driver over the shared backend repository, not a live adapter.

Commit the durable execution-unknown receipt BEFORE entering the existing fake
runner. A new driver/session never repeats an unknown execution. No engine, token
storage, scheduler, SSH, model configuration or HTTP endpoints are created here.

H08-S10-11: Also provides the pure-stdlib 3-axis worker liveness snapshot classifier
and `checked_seat_stop` precondition guard (usable without optional server deps).
"""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any
from uuid import uuid4

from harness.subagent_registry import (
    ACTIVITY_LIVENESS_VALUES,
    RESUMABILITY_VALUES,
    SESSION_LIVENESS_VALUES,
    SeatStopPrecondition,
    SeatStopResult,
    WorkerLiveness,
    WorkerSeat,
    checked_seat_stop,
    classify_worker_liveness,
)

try:
    from swarmdeck.services import harness_bindings as bindings
except ImportError:  # pragma: no cover — optional server_deps
    bindings = None  # type: ignore[assignment]

try:
    from harness.offline_worker import Assignment, FakeRuntime, FakeTransport, OfflineWorker, WorkerError
except ImportError:  # pragma: no cover — optional server_deps
    Assignment = Any  # type: ignore[misc,assignment]
    FakeRuntime = None  # type: ignore[misc,assignment]
    FakeTransport = None  # type: ignore[misc,assignment]
    OfflineWorker = None  # type: ignore[misc,assignment]

    class WorkerError(ValueError):  # type: ignore[no-redef]
        """Fail closed; errors contain no untrusted payload or paths."""


def liveness_from_snapshot(
    snapshot: dict[str, Any] | None,
    *,
    execution_unknown: bool = False,
    has_resume_state: bool | None = None,
    verified_at: float | None = None,
    evidence: str = "",
) -> WorkerLiveness:
    """Map an optional runtime transport snapshot to an honest 3-axis `WorkerLiveness`.

    Missing snapshots or missing fields never guess `"active"` or `"quiescent"`;
    they honestly report `"not_verified"` or `"unknown"`.
    """
    if snapshot is None:
        return classify_worker_liveness(
            execution_unknown=execution_unknown,
            has_resume_state=has_resume_state,
            verified_at=verified_at,
            evidence=evidence or "no_snapshot",
        )
    raw_executing = snapshot.get("executing")
    executing = raw_executing if isinstance(raw_executing, bool) else None
    raw_children = snapshot.get("pending_children")
    if isinstance(raw_children, (list, set, tuple, frozenset)):
        pending_children: int | None = len(raw_children)
    elif type(raw_children) is int and raw_children >= 0:
        pending_children = raw_children
    elif isinstance(raw_children, bool):
        pending_children = 1 if raw_children else 0
    else:
        pending_children = None
    raw_stopped = snapshot.get("stopped")
    session_stopped = raw_stopped if isinstance(raw_stopped, bool) else None
    raw_alive = snapshot.get("alive")
    if isinstance(raw_alive, bool):
        session_alive: bool | None = raw_alive
    elif executing is True:
        session_alive = True
    elif executing is False and pending_children == 0 and session_stopped is not True:
        session_alive = False if snapshot.get("exited") is True else None
    else:
        session_alive = None
    return classify_worker_liveness(
        session_alive=session_alive,
        session_stopped=session_stopped,
        executing=executing,
        pending_children=pending_children,
        has_resume_state=has_resume_state,
        execution_unknown=execution_unknown,
        verified_at=verified_at,
        evidence=evidence,
    )


class PersistentOfflineWorker:
    def __init__(self, sessionmaker, worker: OfflineWorker) -> None:
        if (OfflineWorker is None or FakeRuntime is None or FakeTransport is None
                or type(worker) is not OfflineWorker or type(worker.runtime) is not FakeRuntime
                or type(worker.transport) is not FakeTransport):
            raise WorkerError("only offline fake worker allowed")
        self.sessions, self.worker = sessionmaker, worker

    def checked_seat_stop(
        self,
        current: WorkerSeat | None,
        precondition: SeatStopPrecondition,
        stop_fn: Callable[[WorkerSeat], bool | None],
    ) -> SeatStopResult:
        """Verify worker identity, seat, epoch/session, and liveness before forced stop."""
        return checked_seat_stop(current, precondition, stop_fn)

    async def execute(self, assignment: Assignment, binding: Any, *, run_token: str):
        if bindings is None:
            raise WorkerError("server bindings unavailable")
        p = self.worker.profile
        auth = {"owner_id": p.owner_id, "server_id": p.server_id}
        if (assignment.owner_id, assignment.server_id, assignment.task_id, assignment.run_id,
                assignment.session_id, assignment.lease_id, assignment.attempt_no, assignment.run_epoch) != (
                binding.owner_id, binding.server_id, binding.task_id, binding.run_id,
                binding.chat_session_id, binding.lease_id, binding.attempt_no, binding.run_epoch):
            raise WorkerError("assignment binding mismatch")
        # This transaction must exit successfully before any filesystem/model effect.
        async with self.sessions.begin() as session:
            await bindings.bind(session, binding, **auth, run_token=run_token)
            receipt, first = await bindings.begin_execution(session, binding, **auth, run_token=run_token)
        if not first:
            return receipt
        # Chat UUID and runtime journal UUID are explicitly different identities.
        runtime_assignment = replace(assignment, session_id=binding.runtime_session_id)
        self.worker.execute(runtime_assignment)
        state = self.worker.transport.snapshot(runtime_assignment, **auth)
        if state["executing"] or state["pending_children"]:
            return receipt
        # Only exact FakeRuntime synchronous return is trusted evidence here.
        async with self.sessions.begin() as session:
            return await bindings.acknowledge_quiescence(
                session, binding, **auth, receipt_id=receipt.receipt_id,
                observation_id=str(uuid4()), exited=True, inventory=set())

    async def recover(self, binding: Any):
        if bindings is None:
            raise WorkerError("server bindings unavailable")
        auth = {"owner_id": self.worker.profile.owner_id, "server_id": self.worker.profile.server_id}
        async with self.sessions.begin() as session:
            return await bindings.recover(session, binding, **auth)


__all__ = [
    "ACTIVITY_LIVENESS_VALUES",
    "PersistentOfflineWorker",
    "RESUMABILITY_VALUES",
    "SESSION_LIVENESS_VALUES",
    "SeatStopPrecondition",
    "SeatStopResult",
    "WorkerError",
    "WorkerLiveness",
    "WorkerSeat",
    "checked_seat_stop",
    "classify_worker_liveness",
    "liveness_from_snapshot",
]
