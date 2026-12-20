"""Temporal awareness helper (strictly A20: time and steps only, never token limits).

Gives agents local time, date rollovers, pause duration between user messages, queue wait time,
and remaining task time budget for swarm subagents. Pure Python standard library only.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class TemporalContext:
    now_iso: str
    local_date: str
    date_changed: bool
    idle_since_last_msg_s: float
    queue_wait_s: float
    remaining_time_s: float | None
    steps_used: int | None = None
    max_steps: int | None = None

    def format_hint(self) -> str:
        """Render a compact one-line temporal hint for prompt/subagent context (A20)."""
        parts = [f"now={self.now_iso}"]
        if self.date_changed:
            parts.append("date_changed=true")
        if self.idle_since_last_msg_s >= 60:
            parts.append(f"idle={int(self.idle_since_last_msg_s)}s")
        if self.queue_wait_s >= 5:
            parts.append(f"queue_wait={int(self.queue_wait_s)}s")
        if self.remaining_time_s is not None:
            parts.append(f"remaining_time={max(0, int(self.remaining_time_s))}s")
        if self.steps_used is not None and self.max_steps is not None:
            parts.append(f"steps={self.steps_used}/{self.max_steps}")
        return "[temporal] " + " ".join(parts)


def build_temporal_context(
    *,
    now_ts: float,
    last_message_ts: float | None = None,
    enqueued_ts: float | None = None,
    task_deadline_ts: float | None = None,
    steps_used: int | None = None,
    max_steps: int | None = None,
    tz: timezone | None = None,
) -> TemporalContext:
    """Build a `TemporalContext` snapshot strictly using wall-clock time and step counts."""
    zone = tz if tz is not None else datetime.now().astimezone().tzinfo or timezone.utc
    now_dt = datetime.fromtimestamp(now_ts, tz=zone)
    local_date = now_dt.strftime("%Y-%m-%d")
    date_changed = False
    idle_s = 0.0
    if last_message_ts is not None:
        last_dt = datetime.fromtimestamp(last_message_ts, tz=zone)
        date_changed = last_dt.strftime("%Y-%m-%d") != local_date
        idle_s = max(0.0, now_ts - last_message_ts)
    queue_wait_s = max(0.0, now_ts - enqueued_ts) if enqueued_ts is not None else 0.0
    remaining_s = max(0.0, task_deadline_ts - now_ts) if task_deadline_ts is not None else None
    return TemporalContext(
        now_iso=now_dt.isoformat(timespec="seconds"),
        local_date=local_date,
        date_changed=date_changed,
        idle_since_last_msg_s=idle_s,
        queue_wait_s=queue_wait_s,
        remaining_time_s=remaining_s,
        steps_used=steps_used,
        max_steps=max_steps,
    )


def remaining_time_for_subagent(
    parent_deadline_ts: float | None,
    *,
    now_ts: float,
    reserve_s: float = 10.0,
) -> float | None:
    """Compute remaining wall-clock budget for a child worker (reserving *reserve_s* for wrap-up)."""
    if parent_deadline_ts is None:
        return None
    return max(0.0, (parent_deadline_ts - now_ts) - max(0.0, reserve_s))


__all__ = ["TemporalContext", "build_temporal_context", "remaining_time_for_subagent"]
