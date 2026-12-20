"""Thin runtime adapter wiring `harness.swarm_monitor` to session `view.json` updates.

Writes `view.json` atomically with `0600` + `O_NOFOLLOW` + `fsync` via `SwarmNarrator`.
Pure Python standard library only.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .swarm_monitor import BoardPost, MemberState, StallAlert, SwarmMonitor, SwarmNarrator


class SwarmRuntime:
    """Coordinates a `SwarmMonitor` watchdog and atomic `view.json` snapshots."""

    def __init__(
        self,
        view_path: Path | str | None = None,
        *,
        stuck_threshold_s: float = 600.0,
        backoff_ticks: int = 3,
        max_alerts_per_stall: int = 3,
    ) -> None:
        self._view_path = Path(view_path) if view_path is not None else None
        self._monitor = SwarmMonitor(
            stuck_threshold_s=stuck_threshold_s,
            backoff_ticks=backoff_ticks,
            max_alerts_per_stall=max_alerts_per_stall,
        )
        self._lock = threading.Lock()
        self._last_alert: StallAlert | None = None
        self._last_view: dict[str, Any] | None = None

    @property
    def view_path(self) -> Path | None:
        return self._view_path

    @property
    def last_alert(self) -> StallAlert | None:
        with self._lock:
            return self._last_alert

    @property
    def last_view(self) -> dict[str, Any] | None:
        with self._lock:
            return dict(self._last_view) if self._last_view is not None else None

    def tick(
        self,
        *,
        headline: str,
        members: Sequence[MemberState],
        posts: Sequence[BoardPost] = (),
        goal_title: str = "",
        phase_label: str = "Execution",
        phase_index: int = 1,
        phase_total: int = 1,
        job_done: bool = False,
        now_ts: float | None = None,
    ) -> tuple[dict[str, Any], StallAlert | None]:
        """Evaluate swarm health and persist `view.json` atomically if configured."""
        ts = time.time() if now_ts is None else now_ts
        with self._lock:
            alert = self._monitor.evaluate(members, posts, now_ts=ts, job_done=job_done)
            self._last_alert = alert
            attention: list[dict[str, Any]] = []
            if alert is not None:
                attention.append({
                    "kind": alert.kind,
                    "target": alert.target,
                    "action": alert.action,
                    "message": alert.message,
                })
            view = SwarmNarrator.build_view(
                headline=headline,
                members=members,
                posts=posts,
                goal_title=goal_title,
                phase_label=phase_label,
                phase_index=phase_index,
                phase_total=phase_total,
                attention=attention,
                now_ts=ts,
            )
            if self._view_path is not None:
                SwarmNarrator.write_view_atomic(self._view_path, view)
            self._last_view = view
            return view, alert


__all__ = ["BoardPost", "MemberState", "StallAlert", "SwarmRuntime"]
