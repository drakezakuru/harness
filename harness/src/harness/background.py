"""S139-03: background tool runs with a completion event and a stop command (TaskStop analogue).

No shell exists in this engine (T-32), so "background" means a read-only tool call on its
own daemon thread: the cycle keeps producing steps, the completion is journaled and delivered
as an observation before the next model turn, and `stop_background` marks the task cancelled
so a late result is discarded. A Python thread cannot be killed; the module never pretends
otherwise (`stop` reports that the call may still be running).
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

MAX_BACKGROUND_TASKS = 4
DEFAULT_AUTO_BACKGROUND_TIMEOUT_MS = 0
AUTO_BACKGROUND_NEVER_ACTIONS = frozenset({"wait_children"})


def validate_auto_background_timeout_ms(value: int) -> int:
    """Validate `auto_background_timeout_ms` (A20 time units: non-negative int ms, 0 = disabled)."""
    if type(value) is not int or value < 0:
        raise ValueError(f"auto_background_timeout_ms must be a non-negative integer (got {value!r})")
    return value


class BackgroundLimitError(ValueError):
    """Too many live background tasks in this agent loop."""


@dataclass(frozen=True)
class AutoBackgroundResult:
    """Structured outcome of executing a tool call with an auto-backgrounding threshold."""
    action: str
    backgrounded: bool
    task_id: str | None = None
    result: str = ""
    elapsed_s: float = 0.0
    timeout_ms: int = 0

    def as_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "action": self.action,
            "backgrounded": self.backgrounded,
            "task_id": self.task_id,
            "elapsed_s": round(self.elapsed_s, 3),
            "timeout_ms": self.timeout_ms,
        }
        if not self.backgrounded:
            payload["result"] = self.result
        return payload


@dataclass
class _Task:
    task_id: str
    action: str
    params: dict[str, Any]
    thread: threading.Thread | None = None
    done_event: threading.Event = field(default_factory=threading.Event)
    done: bool = False
    cancelled: bool = False
    ok: bool = False
    result: str = ""
    error: str = ""
    exc: BaseException | None = None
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

    def __init__(
        self,
        *,
        max_tasks: int = MAX_BACKGROUND_TASKS,
        clock: Callable[[], float] = time.monotonic,
        auto_background_timeout_ms: int = DEFAULT_AUTO_BACKGROUND_TIMEOUT_MS,
    ) -> None:
        self._lock = threading.Lock()
        self._max_tasks = max(1, int(max_tasks))
        self._clock = clock
        self._auto_background_timeout_ms = validate_auto_background_timeout_ms(auto_background_timeout_ms)
        self._tasks: dict[str, _Task] = {}
        self._events: list[BackgroundEvent] = []
        self._owner_id = uuid.uuid4().hex
        self._closed = False
        self._seq = 0

    @property
    def auto_background_timeout_ms(self) -> int:
        return self._auto_background_timeout_ms

    @auto_background_timeout_ms.setter
    def auto_background_timeout_ms(self, value: int) -> None:
        self._auto_background_timeout_ms = validate_auto_background_timeout_ms(value)

    def start(self, action: str, params: dict[str, Any], invoke: Callable[[], str]) -> str:
        with self._lock:
            if self._closed:
                raise BackgroundLimitError("владелец фоновых задач уже закрыт")
            live = sum(1 for task in self._tasks.values() if task.thread is not None and task.thread.is_alive())
            if live >= self._max_tasks:
                raise BackgroundLimitError(
                    f"уже выполняется {live} фоновых задач (предел {self._max_tasks}); "
                    "дождись события завершения или останови задачу"
                )
            self._seq += 1
            task_id = f"bg-{self._owner_id}-{self._seq}"
            task = _Task(task_id=task_id, action=action, params=dict(params))
            thread = threading.Thread(target=self._run, args=(task, invoke), name=f"sqwidix-{task_id}", daemon=True)
            task.thread = thread
            self._tasks[task_id] = task
            thread.start()
            return task_id

    def run_with_auto_background(
        self,
        action: str,
        params: dict[str, Any],
        invoke: Callable[[], str],
        *,
        timeout_ms: int | None = None,
    ) -> AutoBackgroundResult:
        """H08-S06-04: run `invoke`, auto-backgrounding it if it exceeds `timeout_ms`.

        - `0` disables auto-backgrounding and executes synchronously.
        - `wait_children` is NEVER auto-backgrounded.
        - On threshold breach, the running operation is NOT cancelled; it remains a tracked
          background task and returns `AutoBackgroundResult(backgrounded=True, task_id=...)`.
        """
        effective_ms = (
            self._auto_background_timeout_ms
            if timeout_ms is None
            else validate_auto_background_timeout_ms(timeout_ms)
        )
        if effective_ms <= 0 or action in AUTO_BACKGROUND_NEVER_ACTIONS:
            started = self._clock()
            result = str(invoke())
            return AutoBackgroundResult(
                action=action,
                backgrounded=False,
                task_id=None,
                result=result,
                elapsed_s=self._clock() - started,
                timeout_ms=effective_ms,
            )

        started = self._clock()
        task_id = self.start(action, params, invoke)
        with self._lock:
            task = self._tasks[task_id]
        task.done_event.wait(timeout=effective_ms / 1000.0)
        with self._lock:
            if task.done:
                self._events = [ev for ev in self._events if ev.task_id != task_id]
                self._tasks.pop(task_id, None)
                if task.exc is not None:
                    raise task.exc
                return AutoBackgroundResult(
                    action=action,
                    backgrounded=False,
                    task_id=None,
                    result=task.result,
                    elapsed_s=task.elapsed_s,
                    timeout_ms=effective_ms,
                )
        return AutoBackgroundResult(
            action=action,
            backgrounded=True,
            task_id=task_id,
            result="",
            elapsed_s=self._clock() - started,
            timeout_ms=effective_ms,
        )

    def _run(self, task: _Task, invoke: Callable[[], str]) -> None:
        started = self._clock()
        result, error, ok = "", "", False
        caught: BaseException | None = None
        try:
            result = str(invoke())
            ok = True
        except Exception as exc:  # noqa: BLE001 — a background tool failure is data, not a crash
            caught = exc
            error = f"{exc.__class__.__name__}: {exc}"
        elapsed = self._clock() - started
        with self._lock:
            task.done, task.ok, task.error, task.exc, task.elapsed_s = True, ok, error, caught, elapsed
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
            task.done_event.set()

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

    def close(self) -> None:
        """Cancel delivery, then join this owner's calls; terminal is not a stop request."""
        with self._lock:
            self._closed = True
            threads = []
            for task in self._tasks.values():
                if not task.done:
                    task.cancelled = True
                if task.thread is not None:
                    threads.append(task.thread)
        for thread in threads:
            if thread is threading.current_thread():
                raise RuntimeError("cannot join the current background worker")
            thread.join()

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


def format_auto_background_response(res: AutoBackgroundResult) -> str:
    """Return raw tool output when synchronous, or structured JSON when auto-backgrounded."""
    if not res.backgrounded:
        return res.result
    return json.dumps(res.as_dict(), ensure_ascii=False)


__all__ = [
    "AUTO_BACKGROUND_NEVER_ACTIONS",
    "AutoBackgroundResult",
    "BackgroundEvent",
    "BackgroundLimitError",
    "BackgroundTasks",
    "DEFAULT_AUTO_BACKGROUND_TIMEOUT_MS",
    "MAX_BACKGROUND_TASKS",
    "format_auto_background_response",
    "format_background_event",
    "validate_auto_background_timeout_ms",
]
