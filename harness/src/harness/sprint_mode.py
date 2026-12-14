"""Optional Sprint worker pacing mode (H08-S04-09, A20 seconds/steps countdown only)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import math
import time
from typing import Any

DEFAULT_SPRINT_SECONDS = 300.0
MIN_SPRINT_SECONDS = 1.0
MAX_SPRINT_SECONDS = 86400.0
DEFAULT_WARN_REMAINING_SECONDS = 30.0


def format_sprint_duration(seconds: float) -> str:
    """Format a non-negative duration in seconds into a compact deterministic string."""
    if not math.isfinite(seconds) or seconds <= 0:
        return "0s"
    total = int(round(seconds))
    if total < 60:
        return f"{total}s"
    minutes, rem = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{rem:02d}s"
    hours, rem_min = divmod(minutes, 60)
    return f"{hours}h{rem_min:02d}m{rem:02d}s"


def format_sprint_annotation(elapsed_seconds: float, remaining_seconds: float) -> str:
    """Return the A20 step time annotation: `[time: elapsed X, left Y]`."""
    elapsed_str = format_sprint_duration(max(0.0, elapsed_seconds))
    left_str = format_sprint_duration(max(0.0, remaining_seconds))
    return f"[time: elapsed {elapsed_str}, left {left_str}]"


@dataclass(frozen=True)
class SprintConfig:
    """Pacing configuration for Sprint worker mode (seconds & optional step cap; never token limits)."""

    enabled: bool = False
    budget_seconds: float = DEFAULT_SPRINT_SECONDS
    warn_remaining_seconds: float = DEFAULT_WARN_REMAINING_SECONDS
    max_steps: int | None = None

    def __post_init__(self) -> None:
        if (
            type(self.budget_seconds) is bool
            or not isinstance(self.budget_seconds, (int, float))
            or not math.isfinite(self.budget_seconds)
            or self.budget_seconds < MIN_SPRINT_SECONDS
            or self.budget_seconds > MAX_SPRINT_SECONDS
        ):
            raise ValueError(
                f"budget_seconds must be finite and within [{MIN_SPRINT_SECONDS}, {MAX_SPRINT_SECONDS}]"
            )
        if (
            type(self.warn_remaining_seconds) is bool
            or not isinstance(self.warn_remaining_seconds, (int, float))
            or not math.isfinite(self.warn_remaining_seconds)
            or self.warn_remaining_seconds < 0
        ):
            raise ValueError("warn_remaining_seconds must be a finite non-negative number")
        if self.max_steps is not None:
            if type(self.max_steps) is not int or self.max_steps < 1:
                raise ValueError("max_steps must be a positive integer or None")


@dataclass(frozen=True)
class SprintSnapshot:
    """Immutable point-in-time pacing snapshot for a Sprint step."""

    step: int
    elapsed_seconds: float
    remaining_seconds: float
    budget_seconds: float
    expired: bool
    warning: bool
    annotation: str


class SprintPacer:
    """Tracks wall-clock monotonic seconds and step count for Sprint worker pacing."""

    def __init__(
        self,
        config: SprintConfig | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config or SprintConfig()
        self._clock = clock
        self._started_at: float = self._clock()
        self._steps: int = 0

    @property
    def config(self) -> SprintConfig:
        return self._config

    @property
    def enabled(self) -> bool:
        return self._config.enabled

    @property
    def steps(self) -> int:
        return self._steps

    def reset(self) -> None:
        self._started_at = self._clock()
        self._steps = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, clock: Callable[[], float] = time.monotonic) -> SprintPacer:
        """Restore monotonic elapsed time; an expired checkpoint stays expired."""
        elapsed = data["elapsed_seconds"]
        steps = data["steps"]
        if (type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0
                or type(steps) is not int or steps < 0):
            raise ValueError("invalid sprint checkpoint")
        pacer = cls(SprintConfig(enabled=data["enabled"] is True, budget_seconds=data["budget_seconds"],
                                max_steps=data.get("max_steps")), clock=clock)
        pacer._started_at -= elapsed
        pacer._steps = steps
        return pacer

    def elapsed_seconds(self) -> float:
        return round(max(0.0, self._clock() - self._started_at), 3)

    def remaining_seconds(self) -> float:
        return round(max(0.0, self._config.budget_seconds - self.elapsed_seconds()), 3)

    def is_expired(self) -> bool:
        if not self._config.enabled:
            return False
        if self.remaining_seconds() <= 0.0:
            return True
        if self._config.max_steps is not None and self._steps >= self._config.max_steps:
            return True
        return False

    def snapshot(self, *, step: int | None = None) -> SprintSnapshot:
        cur_step = self._steps if step is None else max(0, int(step))
        elapsed = self.elapsed_seconds()
        remaining = round(max(0.0, self._config.budget_seconds - elapsed), 3)
        expired = self._config.enabled and (
            remaining <= 0.0
            or (self._config.max_steps is not None and cur_step >= self._config.max_steps)
        )
        warning = self._config.enabled and not expired and remaining <= self._config.warn_remaining_seconds
        annotation = format_sprint_annotation(elapsed, remaining)
        return SprintSnapshot(
            step=cur_step,
            elapsed_seconds=elapsed,
            remaining_seconds=remaining,
            budget_seconds=float(self._config.budget_seconds),
            expired=expired,
            warning=warning,
            annotation=annotation,
        )

    def record_step(self, step: int | None = None) -> SprintSnapshot:
        if step is None:
            self._steps += 1
        else:
            if type(step) is not int or step < 0:
                raise ValueError("step must be a non-negative integer")
            self._steps = step
        return self.snapshot(step=self._steps)

    def annotate_step(self, text: str, *, step: int | None = None) -> str:
        """Attach `[time: elapsed ..., left ...]` annotation when Sprint mode is enabled."""
        if not self._config.enabled:
            return text
        snap = self.snapshot(step=step)
        clean = text.strip()
        if not clean:
            return snap.annotation
        return f"{snap.annotation} {clean}"

    def to_dict(self) -> dict[str, Any]:
        snap = self.snapshot()
        return {
            "mode": "sprint",
            "enabled": self._config.enabled,
            "budget_seconds": snap.budget_seconds,
            "elapsed_seconds": snap.elapsed_seconds,
            "remaining_seconds": snap.remaining_seconds,
            "steps": snap.step,
            "max_steps": self._config.max_steps,
            "expired": snap.expired,
            "warning": snap.warning,
            "annotation": snap.annotation,
        }
