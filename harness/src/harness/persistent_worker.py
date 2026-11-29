"""Offline-only driver over the shared backend repository, not a live adapter.

Commit the durable execution-unknown receipt BEFORE entering the existing fake
runner. A new driver/session never repeats an unknown execution. No engine, token
storage, scheduler, SSH, model configuration or HTTP endpoints are created here.
"""
from dataclasses import replace
from uuid import uuid4

from swarmdeck.services import harness_bindings as bindings

from harness.offline_worker import Assignment, FakeRuntime, FakeTransport, OfflineWorker, WorkerError


class PersistentOfflineWorker:
    def __init__(self, sessionmaker, worker: OfflineWorker) -> None:
        if (type(worker) is not OfflineWorker or type(worker.runtime) is not FakeRuntime
                or type(worker.transport) is not FakeTransport):
            raise WorkerError("only offline fake worker allowed")
        self.sessions, self.worker = sessionmaker, worker

    async def execute(self, assignment: Assignment, binding: bindings.Binding, *, run_token: str):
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

    async def recover(self, binding: bindings.Binding):
        auth = {"owner_id": self.worker.profile.owner_id, "server_id": self.worker.profile.server_id}
        async with self.sessions.begin() as session:
            return await bindings.recover(session, binding, **auth)
