"""Local, demand-driven worker processes for operator-configured commands.

Commands are trusted deployment configuration, not task payloads. The caller
owns this executor as a context manager. A command must not daemonize; direct
workspace edits are not durable checkpoints.
"""

from __future__ import annotations

import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from harness.distributed.errors import StoreError
from harness.distributed.executor import Submission
from harness.distributed.model import ExecutionResult, TaskContext


class ProcessExecutor:
    """POSIX worker-per-lease; idle capacity consumes no processes."""

    def __init__(self, commands: Mapping[str, Sequence[str]]) -> None:
        if os.name != "posix":
            raise StoreError("executor:posix_required")
        self._commands = {}
        for role, argv in commands.items():
            if (isinstance(argv, str) or not argv or not all(isinstance(arg, str) for arg in argv)
                    or not Path(argv[0]).is_absolute()):
                raise StoreError("executor:absolute_argv_required")
            self._commands[role] = tuple(argv)
        self._running: dict[str, tuple[subprocess.Popen, Submission]] = {}
        self._spawned = self._reaped = self._peak = 0
        self._closed = False

    def __enter__(self) -> ProcessExecutor:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def submit(self, context: TaskContext) -> str:
        if self._closed:
            raise StoreError("executor:closed")
        argv = self._commands.get(context.task.role)
        if argv is None:
            raise StoreError("executor:role_not_configured")
        handle = context.lease_id
        if handle in self._running:
            raise StoreError("executor:duplicate_lease")
        proc = subprocess.Popen(
            argv, cwd=context.worktree_path, start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env={"PATH": os.defpath, "HARNESS_TASK_ID": context.task.task_id,
                 "HARNESS_LEASE_EPOCH": str(context.lease_epoch),
                 "HARNESS_RESUME_FROM": str(context.resume_from)},
        )
        self._running[handle] = proc, Submission(handle, context, state="running")
        self._spawned += 1
        self._peak = max(self._peak, len(self._running))
        return handle

    def poll(self) -> list[Submission]:
        completed = []
        for handle, (proc, submission) in list(self._running.items()):
            code = proc.poll()
            if code is None:
                continue
            self._running.pop(handle)
            self._reaped += 1
            submission.state = "done"
            submission.result = ExecutionResult(code == 0, f"worker_exit:{code}")
            completed.append(submission)
        return completed

    def cancel(self, handle: str) -> bool:
        entry = self._running.get(handle)
        if entry is None:
            return False
        proc, _ = entry
        # The leader has not been waited on, so its process group ID cannot
        # have been recycled. Kill the group before releasing the reservation.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            return self._reap(handle, proc)
        return self._reap(handle, proc)

    def _reap(self, handle: str, proc: subprocess.Popen) -> bool:
        proc.wait(timeout=5)
        del self._running[handle]
        self._reaped += 1
        return True

    def close(self) -> None:
        self._closed = True
        for handle in list(self._running):
            self.cancel(handle)

    def metrics(self) -> dict[str, int]:
        return {"spawned": self._spawned, "reaped": self._reaped,
                "active": len(self._running), "peak": self._peak}
