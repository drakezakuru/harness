"""API key rotation pool (opaque IDs + cooldown, zero secret logging) and proxy secret injection boundaries.

Pure Python standard library only.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class KeySlotStatus:
    key_id: str
    available: bool
    cooldown_remaining_s: float


class ApiKeyRotationPool:
    """Rotates API keys by opaque ID without ever exposing raw key values in status/logs."""

    def __init__(self, key_ids_and_values: Sequence[tuple[str, str]]) -> None:
        if not key_ids_and_values:
            raise ValueError("ApiKeyRotationPool requires at least one key")
        self._lock = threading.Lock()
        self._order = [kid for kid, _ in key_ids_and_values]
        self._values = dict(key_ids_and_values)
        self._cooldown_until: dict[str, float] = {}
        self._cursor = 0

    def acquire(self, *, now_ts: float | None = None) -> tuple[str, str] | None:
        ts = time.time() if now_ts is None else now_ts
        with self._lock:
            n = len(self._order)
            for offset in range(n):
                idx = (self._cursor + offset) % n
                kid = self._order[idx]
                if self._cooldown_until.get(kid, 0.0) <= ts:
                    self._cursor = (idx + 1) % n
                    return kid, self._values[kid]
            return None

    def mark_cooldown(self, key_id: str, duration_s: float, *, now_ts: float | None = None) -> None:
        ts = time.time() if now_ts is None else now_ts
        with self._lock:
            if key_id in self._values:
                self._cooldown_until[key_id] = ts + max(0.0, duration_s)

    def statuses(self, *, now_ts: float | None = None) -> list[KeySlotStatus]:
        """Return opaque IDs and cooldown state only — never raw secrets."""
        ts = time.time() if now_ts is None else now_ts
        with self._lock:
            return [
                KeySlotStatus(
                    key_id=kid,
                    available=self._cooldown_until.get(kid, 0.0) <= ts,
                    cooldown_remaining_s=max(0.0, self._cooldown_until.get(kid, 0.0) - ts),
                )
                for kid in self._order
            ]


__all__ = ["ApiKeyRotationPool", "KeySlotStatus"]
