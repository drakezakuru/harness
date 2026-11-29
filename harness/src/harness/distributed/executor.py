"""Executors for placed tasks.

The orchestrator is deterministic in tests: ``ManualExecutor`` records submissions
and lets the test complete them (or run them inline). ``ThreadedExecutor`` runs
real threads around a ``TaskRunner`` so overlap and auto-scaling can be observed
on a real concurrency path, not only asserted.

A runner receives a ``TaskContext`` and returns ``ExecutionResult``. Raising is a
crash: the orchestrator keeps the lease for fencing and the task is recovered when
the lease expires (the restart path).
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from harness.distributed.model import ExecutionResult, TaskContext

TaskRunner = Callable[[TaskContext], ExecutionResult]


@dataclass
class Submission:
    handle: str
    context: TaskContext
    state: str = "submitted"  # submitted | done | crashed | cancelled
    result: ExecutionResult | None = None
    error: BaseException | None = None


class Executor(Protocol):
    def submit(self, context: TaskContext) -> str: ...

    def poll(self) -> list[Submission]: ...

    def cancel(self, handle: str) -> bool: ...


class ManualExecutor:
    """No threads. ``run_pending`` executes queued submissions inline and returns completion records."""

    def __init__(self, runner: TaskRunner) -> None:
        self._runner = runner
        self._lock = threading.RLock()
        self._counter = 0
        self._pending: list[Submission] = []
        self._completed: list[Submission] = []

    def submit(self, context: TaskContext) -> str:
        with self._lock:
            self._counter += 1
            handle = f"sub-{self._counter}"
            self._pending.append(Submission(handle=handle, context=context))
            return handle

    def run_pending(self) -> list[Submission]:
        with self._lock:
            pending, self._pending = self._pending, []
        for submission in pending:
            self._execute(submission)
        with self._lock:
            self._completed.extend(pending)
        return list(pending)

    def _execute(self, submission: Submission) -> None:
        try:
            submission.result = self._runner(submission.context)
            submission.state = "done"
        except BaseException as exc:  # noqa: BLE001 - a crash is data for the recovery path
            submission.error = exc
            submission.state = "crashed"

    def poll(self) -> list[Submission]:
        with self._lock:
            completed, self._completed = self._completed, []
        return completed

    def cancel(self, handle: str) -> bool:
        with self._lock:
            for submission in list(self._pending):
                if submission.handle == handle:
                    self._pending.remove(submission)
                    submission.state = "cancelled"
                    self._completed.append(submission)
                    return True
            for submission in self._completed:
                if submission.handle == handle:
                    submission.state = "cancelled"
                    return True
        return False

    def pending(self) -> list[Submission]:
        with self._lock:
            return list(self._pending)


class ThreadedExecutor:
    """Real threads. ``poll`` collects finished submissions; ``wait`` is a test helper."""

    def __init__(self, runner: TaskRunner) -> None:
        self._runner = runner
        self._lock = threading.RLock()
        self._counter = 0
        self._inflight: dict[str, Submission] = {}
        self._completed: list[Submission] = []
        self._finished = threading.Semaphore(0)

    def submit(self, context: TaskContext) -> str:
        with self._lock:
            self._counter += 1
            handle = f"thr-{self._counter}"
            submission = Submission(handle=handle, context=context)
            self._inflight[handle] = submission
        thread = threading.Thread(target=self._run, args=(submission,), name=handle, daemon=True)
        submission.state = "running"
        thread.start()
        return handle

    def _run(self, submission: Submission) -> None:
        try:
            submission.result = self._runner(submission.context)
            submission.state = "done"
        except BaseException as exc:  # noqa: BLE001
            submission.error = exc
            submission.state = "crashed"
        with self._lock:
            self._inflight.pop(submission.handle, None)
            self._completed.append(submission)
        self._finished.release()

    def poll(self) -> list[Submission]:
        with self._lock:
            completed, self._completed = self._completed, []
        return completed

    def cancel(self, handle: str) -> bool:
        with self._lock:
            submission = self._inflight.get(handle)
        if submission is None:
            return False
        submission.state = "cancelled"
        return True

    def wait(self, timeout: float | None = None) -> bool:
        return self._finished.acquire(timeout=timeout)

    def drain(self, timeout: float = 5.0) -> list[Submission]:
        done: list[Submission] = []
        while True:
            if not self._finished.acquire(timeout=timeout):
                break
            done.extend(self.poll())
        return done
