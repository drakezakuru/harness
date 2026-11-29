"""Daemon thread pool with caller-context propagation: TOOLS-1 of the spec."""

from __future__ import annotations

import queue
import threading
from concurrent.futures import Future
from contextvars import copy_context
from typing import Any, Callable


class DaemonPool:
    """Bounded pool whose workers are daemon threads and never block interpreter exit.

    Each task runs in a copy of the submitting context so contextvars set by the
    caller are visible on the worker even when it was started for another task.
    """

    def __init__(self, max_workers: int = 8, *, name: str = "hermesrooms-worker") -> None:
        if max_workers < 1:
            raise ValueError("max_workers must be >= 1")
        self.max_workers = max_workers
        self._queue: queue.Queue = queue.Queue()
        self._closed = False
        self._lock = threading.Lock()
        self.threads: list[threading.Thread] = []
        for index in range(max_workers):
            thread = threading.Thread(
                target=self._worker,
                name=f"{name}-{index}",
                daemon=True,
            )
            thread.start()
            self.threads.append(thread)

    def submit(self, fn: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Future:
        with self._lock:
            if self._closed:
                raise RuntimeError("pool is shut down")
            context = copy_context()
            future: Future = Future()
            self._queue.put((future, context, fn, args, kwargs))
        return future

    def _worker(self) -> None:
        while True:
            item = self._queue.get()
            if item is None:
                return
            future, context, fn, args, kwargs = item
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(context.run(fn, *args, **kwargs))
            except BaseException as exc:
                future.set_exception(exc)

    def shutdown(self, *, wait: bool = False) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for _ in self.threads:
                self._queue.put(None)
        if wait:
            for thread in self.threads:
                thread.join(timeout=5.0)

    def active_workers(self) -> int:
        return sum(1 for thread in self.threads if thread.is_alive())
