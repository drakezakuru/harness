"""Mid-flight steering for running subagents with partial-result preservation.

Pure Python standard library only.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field


@dataclass(frozen=True)
class SteeringNote:
    instruction: str
    stop_early: bool = False
    ts: float = field(default_factory=time.time)


@dataclass(frozen=True)
class PartialResult:
    worker_id: str
    summary: str
    modified_files: tuple[str, ...]
    stopped_early: bool
    ts: float = field(default_factory=time.time)


class MidFlightSteerQueue:
    """Thread-safe inbox for live worker steering and clean early-stop snapshots."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._notes: dict[str, list[SteeringNote]] = {}
        self._partials: dict[str, PartialResult] = {}

    def push(self, worker_id: str, instruction: str, *, stop_early: bool = False) -> SteeringNote:
        note = SteeringNote(instruction=instruction.strip(), stop_early=stop_early)
        with self._lock:
            self._notes.setdefault(worker_id, []).append(note)
        return note

    def drain(self, worker_id: str) -> list[SteeringNote]:
        with self._lock:
            notes = self._notes.pop(worker_id, [])
            return notes

    def save_partial(
        self,
        worker_id: str,
        *,
        summary: str,
        modified_files: list[str] | tuple[str, ...] = (),
        stopped_early: bool = True,
    ) -> PartialResult:
        res = PartialResult(
            worker_id=worker_id,
            summary=summary,
            modified_files=tuple(modified_files),
            stopped_early=stopped_early,
        )
        with self._lock:
            self._partials[worker_id] = res
        return res

    def get_partial(self, worker_id: str) -> PartialResult | None:
        with self._lock:
            return self._partials.get(worker_id)


__all__ = ["MidFlightSteerQueue", "PartialResult", "SteeringNote"]
