"""Cooperative cancellation token for graceful stop & interrupt (`ENGINE-PLAN.md §6`)."""

from __future__ import annotations

import threading
from typing import Literal

StopMode = Literal["graceful", "interrupt"]
Effect = Literal["none", "applied", "unknown"]


class CancelToken:
    """Thread-safe cancellation token distinguishing graceful stop from interrupt."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._event = threading.Event()
        self._mode: StopMode = "graceful"
        self._reason: str = ""
        self._effect: Effect = "none"
        self._deferred: bool = False
        self._deferred_reason: str = ""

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

    def set_effect(self, effect: Effect) -> None:
        if effect not in ("none", "applied", "unknown"):
            raise ValueError(f"invalid effect: {effect!r}")
        with self._lock:
            self._effect = effect

    def wait(self, timeout: float | None = None) -> bool:
        return self._event.wait(timeout=timeout)
