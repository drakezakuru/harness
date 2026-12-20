"""Dependency-ordered wave scheduler and thread-safe DAG task lock-and-claim.

Pure Python standard library only.
"""

from __future__ import annotations

import threading
from collections.abc import Sequence
from dataclasses import dataclass, field


class CyclicDependencyError(ValueError):
    """Raised when a task dependency graph contains a cycle."""


@dataclass(frozen=True)
class DagTask:
    task_id: str
    depends_on: tuple[str, ...] = ()
    owned_paths: tuple[str, ...] = ()


def schedule_waves(tasks: Sequence[DagTask]) -> list[list[str]]:
    """Return tasks grouped into dependency-ordered execution waves.

    Raises ``CyclicDependencyError`` if dependencies contain a cycle or missing ID.
    """
    by_id = {t.task_id: t for t in tasks}
    for t in tasks:
        for dep in t.depends_on:
            if dep not in by_id:
                raise CyclicDependencyError(f"missing dependency {dep!r} for task {t.task_id!r}")

    remaining: dict[str, set[str]] = {t.task_id: set(t.depends_on) for t in tasks}
    waves: list[list[str]] = []

    while remaining:
        ready = sorted(tid for tid, deps in remaining.items() if not deps)
        if not ready:
            raise CyclicDependencyError(f"dependency cycle involving: {sorted(remaining)}")
        waves.append(ready)
        ready_set = set(ready)
        for tid in ready:
            del remaining[tid]
        for deps in remaining.values():
            deps -= ready_set

    return waves


@dataclass
class TaskLockState:
    claimed_by: str | None = None
    completed: bool = False
    depends_on: tuple[str, ...] = ()
    history: list[str] = field(default_factory=list)


class DagLockRegistry:
    """Thread-safe lock-and-claim registry for DAG swarm tasks."""

    def __init__(self, tasks: Sequence[DagTask]) -> None:
        schedule_waves(tasks)  # fail closed on cycles or missing deps
        self._lock = threading.Lock()
        self._tasks: dict[str, TaskLockState] = {
            t.task_id: TaskLockState(depends_on=t.depends_on) for t in tasks
        }

    def claim(self, task_id: str, worker_id: str) -> bool:
        with self._lock:
            state = self._tasks.get(task_id)
            if state is None or state.completed or state.claimed_by is not None:
                return False
            if any(not self._tasks[dep].completed for dep in state.depends_on):
                return False
            state.claimed_by = worker_id
            state.history.append(f"claimed:{worker_id}")
            return True

    def release(self, task_id: str, worker_id: str, *, completed: bool = False) -> bool:
        with self._lock:
            state = self._tasks.get(task_id)
            if state is None or state.claimed_by != worker_id:
                return False
            state.claimed_by = None
            if completed:
                state.completed = True
                state.history.append(f"completed:{worker_id}")
            else:
                state.history.append(f"released:{worker_id}")
            return True

    def status(self, task_id: str) -> dict[str, object] | None:
        with self._lock:
            state = self._tasks.get(task_id)
            if state is None:
                return None
            return {
                "claimed_by": state.claimed_by,
                "completed": state.completed,
                "depends_on": list(state.depends_on),
            }


__all__ = ["CyclicDependencyError", "DagLockRegistry", "DagTask", "schedule_waves"]
