"""Cooperative cancellation token for graceful stop & interrupt (`ENGINE-PLAN.md §6`)."""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Literal

StopMode = Literal["graceful", "interrupt"]
Effect = Literal["none", "applied", "unknown"]


@dataclass(frozen=True)
class ToolBoundary:
    """Active tool call visible to cancellation consumers (e.g. sidecar deferral)."""

    boundary_id: int
    tool: str
    step: int | None
    interruptible: bool


class CancelToken:
    """Thread-safe cancellation token distinguishing graceful stop from interrupt."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._mode: StopMode = "graceful"
        self._reason: str = ""
        self._effect: Effect = "none"
        self._effect_explicit: bool = False
        self._deferred: bool = False
        self._deferred_reason: str = ""
        self._boundaries: dict[int, ToolBoundary] = {}
        self._next_boundary: int = 0

    def request(self, mode: StopMode = "graceful", reason: str = "user") -> None:
        if mode not in ("graceful", "interrupt"):
            raise ValueError(f"invalid stop mode: {mode!r}")
        with self._lock:
            # Escalating from graceful to interrupt is allowed; downgrading is ignored.
            if not self._event.is_set() or (self._mode == "graceful" and mode == "interrupt"):
                self._mode = mode
            if not self._reason or mode == "interrupt":
                self._reason = reason or "user"
            self._event.set()

    @property
    def is_deferred(self) -> bool:
        with self._lock:
            return self._deferred

    @property
    def deferred_reason(self) -> str:
        with self._lock:
            return self._deferred_reason

    def mark_deferred(self, reason: str = "uninterruptible_boundary") -> None:
        with self._lock:
            self._deferred = True
            self._deferred_reason = reason

    def clear_deferred(self) -> None:
        with self._lock:
            self._deferred = False
            self._deferred_reason = ""

    def begin_boundary(self, tool: str, step: int | None = None, *,
                       interruptible: bool = False) -> int:
        """Register an in-flight tool call; returns the boundary id for end/update."""
        with self._lock:
            self._next_boundary += 1
            boundary_id = self._next_boundary
            self._boundaries[boundary_id] = ToolBoundary(boundary_id, str(tool), step, bool(interruptible))
            return boundary_id

    def set_boundary_interruptible(self, boundary_id: int | None, interruptible: bool) -> None:
        """Switch a boundary from an interruptible pre-check phase to uninterruptible work."""
        if boundary_id is None:
            return
        with self._lock:
            current = self._boundaries.get(boundary_id)
            if current is not None:
                self._boundaries[boundary_id] = ToolBoundary(
                    current.boundary_id, current.tool, current.step, bool(interruptible))

    def end_boundary(self, boundary_id: int | None) -> None:
        if boundary_id is None:
            return
        with self._lock:
            self._boundaries.pop(boundary_id, None)

    def active_boundary(self) -> ToolBoundary | None:
        """Return the active uninterruptible boundary if any, else the latest active one."""
        with self._lock:
            if not self._boundaries:
                return None
            active = list(self._boundaries.values())
            for boundary in reversed(active):
                if not boundary.interruptible:
                    return boundary
            return active[-1]

    def has_uninterruptible_boundary(self) -> bool:
        with self._lock:
            return any(not boundary.interruptible for boundary in self._boundaries.values())

    @property
    def is_set(self) -> bool:
        return self._event.is_set()

    @property
    def is_interrupt(self) -> bool:
        with self._lock:
            return self._event.is_set() and self._mode == "interrupt"

    @property
    def mode(self) -> StopMode:
        with self._lock:
            return self._mode

    @property
    def reason(self) -> str:
        with self._lock:
            return self._reason

    @property
    def effect(self) -> Effect:
        with self._lock:
            return self._effect

    def set_effect(self, effect: Effect, *, promote: bool = False) -> None:
        if effect not in ("none", "applied", "unknown"):
            raise ValueError(f"invalid effect: {effect!r}")
        with self._lock:
            if not promote:
                self._effect = effect
                self._effect_explicit = True
                return
            if self._effect_explicit:
                return
            # Observed evidence only moves forward: unknown dominates applied,
            # applied upgrades none, and promoting never downgrades or clears.
            if effect == "unknown":
                self._effect = "unknown"
            elif effect == "applied" and self._effect == "none":
                self._effect = "applied"

    def wait(self, timeout: float | None = None) -> bool:
        return self._event.wait(timeout=timeout)
