"""Node-scoped coordinator port; transport must authenticate the bound node.

Only the coordinator opens SQLite. An abandoned assignment expires; a claim
is not replayed if its response may have reached the worker.
"""
from __future__ import annotations

from dataclasses import dataclass
from queue import Empty, SimpleQueue
from threading import RLock

from harness.distributed.errors import LeaseError
from harness.distributed.executor import Submission
from harness.distributed.model import ExecutionResult, NodeObservation, TaskContext, TaskSpec, TaskState
from harness.distributed.worktree import Workspace, snapshot_path


@dataclass(frozen=True)
class Assignment:
    task: TaskSpec
    lease_id: str
    epoch: int
    attempt: int
    files: tuple[tuple[str, bytes], ...]
    checkpoint: dict | None

    def materialize(self, root, *, git_repository=None):
        return Workspace(root, git_repository).materialize(
            self.task.task_id, self.task.git_commit, self.epoch, self.files, self.checkpoint,
        )


class PullExecutor:
    worker_renews = True
    worker_materializes = True

    def __init__(self, node_id: str) -> None:
        self.node_id = node_id
        self._pending: dict[str, Submission] = {}
        self._claimed: dict[str, Submission] = {}
        self._completed: SimpleQueue[Submission] = SimpleQueue()
        self._lock = RLock()

    def observe(self, orchestrator, observation: NodeObservation) -> bool:
        if observation.node_id != self.node_id:
            raise LeaseError("node:identity_mismatch")
        return orchestrator.heartbeat(observation)

    def submit(self, context: TaskContext) -> str:
        if context.node_id != self.node_id:
            raise LeaseError("node:identity_mismatch")
        with self._lock:
            handle = context.lease_id
            if handle in self._pending or handle in self._claimed:
                raise LeaseError("lease:duplicate")
            self._pending[handle] = Submission(handle, context)
            return handle

    def claim(self) -> Assignment | None:
        with self._lock:
            if not self._pending:
                return None
            handle = next(iter(self._pending))
            submission = self._pending.pop(handle)
            self._claimed[handle] = submission
        ctx = submission.context
        # The scheduler takes SQLite before the executor lock, so release the
        # executor lock before acquiring the fence.
        with ctx.orchestrator.fenced(ctx):
            store = ctx.orchestrator.store
            task_id = ctx.task.task_id
            return Assignment(ctx.task, handle, ctx.lease_epoch, ctx.attempt,
                              tuple((path, data) for path, data, _ in store.list_worktree_files(task_id)),
                              store.read_checkpoint(task_id))

    def _context(self, lease_id: str, epoch: int) -> TaskContext:
        with self._lock:
            submission = self._claimed.get(lease_id)
            if submission is None or submission.context.lease_epoch != epoch:
                raise LeaseError("lease:fenced")
            return submission.context

    def heartbeat(self, lease_id: str, epoch: int) -> None:
        ctx = self._context(lease_id, epoch)
        if not ctx.renew_lease():
            raise LeaseError("lease:fenced")

    def checkpoint(self, lease_id: str, epoch: int, step: int, payload: dict,
                   files: dict[str, bytes]) -> None:
        ctx = self._context(lease_id, epoch)
        with ctx.orchestrator.fenced(ctx):
            store = ctx.orchestrator.store
            task_id = ctx.task.task_id
            if step < store.checkpoint_step(task_id):
                raise LeaseError("checkpoint:stale")
            now = ctx.orchestrator._now(None)
            for path, data in files.items():
                store.put_worktree_file(task_id, snapshot_path(path), data, now=now)
            store.save_checkpoint(task_id, step, payload, now=now)

    def claim_effect(self, lease_id: str, epoch: int, step_id: str) -> bool:
        return self._context(lease_id, epoch).claim_effect(step_id)

    def complete(self, lease_id: str, epoch: int, result: ExecutionResult) -> None:
        ctx = self._context(lease_id, epoch)
        orch = ctx.orchestrator
        if not isinstance(result, ExecutionResult) or type(result.success) is not bool:
            raise ValueError("result:invalid")
        with orch._lock:
            with orch.fenced(ctx):
                now = orch._now(None)
                orch.store.finish_task(ctx.task.task_id, TaskState.DONE if result.success else TaskState.FAILED,
                                       reason=result.detail or None, now=now)
                orch.leases.release(lease_id, now=now)
            with self._lock:
                submission = self._claimed.pop(lease_id)
                submission.result = result
                submission.state = "persisted"
                self._completed.put(submission)

    def poll(self) -> list[Submission]:
        result = []
        while True:
            try:
                result.append(self._completed.get_nowait())
            except Empty:
                return result

    def cancel(self, handle: str) -> bool:
        with self._lock:
            return (self._pending.pop(handle, None) or self._claimed.pop(handle, None)) is not None
