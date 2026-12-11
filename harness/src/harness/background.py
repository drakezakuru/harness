"""S139-03: background tool runs with a completion event and a stop command (TaskStop analogue).

No shell exists in this engine (T-32), so "background" means a read-only tool call on its
own daemon thread: the cycle keeps producing steps, the completion is journaled and delivered
as an observation before the next model turn, and `stop_background` marks the task cancelled
so a late result is discarded. A Python thread cannot be killed; the module never pretends
otherwise (`stop` reports that the call may still be running).
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

MAX_BACKGROUND_TASKS = 4


class BackgroundLimitError(ValueError):
    """Too many live background tasks in this agent loop."""


@dataclass
class _Task:
    task_id: str
    action: str
    params: dict[str, Any]
    thread: threading.Thread | None = None
    done: bool = False
    cancelled: bool = False
    ok: bool = False
    result: str = ""
    error: str = ""
    elapsed_s: float = 0.0


@dataclass(frozen=True)
class BackgroundEvent:
    task_id: str
    action: str
    ok: bool
    result: str
    error: str
    elapsed_s: float
    cancelled: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "action": self.action,
            "ok": self.ok,
            "elapsed_s": round(self.elapsed_s, 3),
            "cancelled": self.cancelled,
            "result_chars": len(self.result),
            **({"error": self.error[:300]} if self.error else {}),
        }


class BackgroundTasks:
    """Owns the daemon threads and the queue of completed, not-yet-delivered events."""

    def __init__(self, *, max_tasks: int = MAX_BACKGROUND_TASKS, clock: Callable[[], float] = time.monotonic) -> None:
        self._lock = threading.Lock()
        self._max_tasks = max(1, int(max_tasks))
        self._clock = clock
        self._tasks: dict[str, _Task] = {}
        self._events: list[BackgroundEvent] = []
        self._seq = 0

    def start(self, action: str, params: dict[str, Any], invoke: Callable[[], str]) -> str:
        with self._lock:
            live = sum(1 for task in self._tasks.values() if task.thread is not None and task.thread.is_alive())
            if live >= self._max_tasks:
                raise BackgroundLimitError(
                    f"уже выполняется {live} фоновых задач (предел {self._max_tasks}); "
                    "дождись события завершения или останови задачу"
                )
            self._seq += 1
            task_id = f"bg-{self._seq}"
            task = _Task(task_id=task_id, action=action, params=dict(params))
            thread = threading.Thread(target=self._run, args=(task, invoke), name=f"sqwidix-{task_id}", daemon=True)
            task.thread = thread
            self._tasks[task_id] = task
            thread.start()
            return task_id

    def _run(self, task: _Task, invoke: Callable[[], str]) -> None:
        started = self._clock()
        result, error, ok = "", "", False
        try:
            result = str(invoke())
            ok = True
        except Exception as exc:  # noqa: BLE001 — a background tool failure is data, not a crash
            error = f"{exc.__class__.__name__}: {exc}"
        elapsed = self._clock() - started
        with self._lock:
            task.done, task.ok, task.error, task.elapsed_s = True, ok, error, elapsed
            task.result = "" if task.cancelled else result
            self._events.append(BackgroundEvent(
                task_id=task.task_id,
                action=task.action,
                ok=ok and not task.cancelled,
                result=task.result,
                error=error,
                elapsed_s=elapsed,
                cancelled=task.cancelled,
            ))

    def stop(self, task_id: str) -> str:
        """`running` — cancelled (late result discarded), `done` — already finished, `missing`."""
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                return "missing"
            if task.done:
                return "done"
            task.cancelled = True
            return "running"

    def running(self) -> list[str]:
        with self._lock:
            return [tid for tid, task in self._tasks.items() if not task.done]

    def drain(self, *, join_s: float = 0.0) -> list[BackgroundEvent]:
        """Return completed, not-yet-delivered events; optionally join live tasks for a bounded time."""
        if join_s > 0:
            deadline = self._clock() + join_s
            with self._lock:
                threads = [task.thread for task in self._tasks.values() if task.thread is not None and not task.done]
            for thread in threads:
                remaining = deadline - self._clock()
                if remaining <= 0:
                    break
                thread.join(timeout=remaining)
        with self._lock:
            events, self._events = self._events, []
            return events

    def wait_for(self, task_id: str, *, timeout_s: float) -> BackgroundEvent | None:
        with self._lock:
            task = self._tasks.get(task_id)
            thread = task.thread if task is not None else None
        if thread is not None:
            thread.join(timeout=max(0.0, timeout_s))
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or not task.done:
                return None
            for index, event in enumerate(self._events):
                if event.task_id == task_id:
                    return self._events.pop(index)
            return BackgroundEvent(
                task_id=task_id, action=task.action, ok=task.ok and not task.cancelled, result=task.result,
                error=task.error, elapsed_s=task.elapsed_s, cancelled=task.cancelled,
            )

    def cancel_all(self) -> list[str]:
        with self._lock:
            cancelled = []
            for task_id, task in self._tasks.items():
                if not task.done:
                    task.cancelled = True
                    cancelled.append(task_id)
            return cancelled


def format_background_event(event: BackgroundEvent) -> str:
    """Observation for a completed background run (the result already passed `_budget`)."""
    if event.cancelled:
        return (f"[фон {event.task_id}: {event.action} остановлен; поздний результат отброшен]")
    if not event.ok:
        return (f"[фон {event.task_id}: {event.action} завершился ошибкой за {event.elapsed_s:.2f} с]\n"
                f"Ошибка инструмента: {event.error}")
    header = f"[фон {event.task_id}: {event.action} завершён за {event.elapsed_s:.2f} с]"
    return f"{header}\n{event.result}" if event.result else header


__all__ = [
    "BackgroundEvent",
    "BackgroundLimitError",
    "BackgroundTasks",
    "MAX_BACKGROUND_TASKS",
    "format_background_event",
]
