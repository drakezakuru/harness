"""Nonblocking terminal progress indicator."""

from __future__ import annotations

import threading
from collections.abc import Callable
from typing import Any

from ..observability import ProgressPhase, render_progress_line


class WorkerProgressIndicator:
    """Неблокирующий индикатор прогресса фонового воркера для CLI/TUI."""

    _FRAMES = ("|", "/", "-", "\\")

    def __init__(self, out_fn: Callable[[str], None] | None = None, *, interval_s: float = 0.2) -> None:
        self._out = out_fn
        self._interval = interval_s
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._step = 0
        self._label = "idle"
        self._phase: ProgressPhase | None = None
        self._detail = ""
        self._reason = ""
        self._next_action = ""
        self._session_id = ""
        self._report_path = ""
        self._tick = 0
        self._last_emitted: tuple[Any, ...] | None = None

    def start(self, label: str = "выполнение", *, phase: ProgressPhase | str | None = None) -> None:
        resolved = (phase if isinstance(phase, ProgressPhase) else ProgressPhase(str(phase))) if phase is not None else None
        with self._lock:
            self._label = label
            self._phase = resolved
            self._last_emitted = None
            self._stop.clear()
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def update(
        self,
        step: int,
        label: str,
        *,
        phase: ProgressPhase | str | None = None,
        detail: str = "",
        reason: str = "",
        next_action: str = "",
        session_id: str = "",
        report_path: str = "",
    ) -> None:
        resolved = (phase if isinstance(phase, ProgressPhase) else ProgressPhase(str(phase))) if phase is not None else None
        with self._lock:
            self._step = step
            self._label = label
            self._phase = resolved
            self._detail = detail
            self._reason = reason
            self._next_action = next_action
            self._session_id = session_id
            self._report_path = report_path

    def _format_locked(self, glyph: str) -> str:
        if self._phase is None:
            return f"[{glyph}] шаг {self._step}: {self._label}"
        line = render_progress_line(
            self._phase,
            step=self._step,
            label=self._label,
            detail=self._detail,
            reason=self._reason,
            next_action=self._next_action,
            session_id=self._session_id,
            report_path=self._report_path,
        )
        return f"[{glyph}] {line}"

    def snapshot(self) -> str:
        with self._lock:
            glyph = self._FRAMES[self._tick % len(self._FRAMES)]
            return self._format_locked(glyph)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            emit: str | None = None
            with self._lock:
                self._tick += 1
                state = (
                    self._step,
                    self._phase,
                    self._label,
                    self._detail,
                    self._reason,
                    self._next_action,
                    self._session_id,
                    self._report_path,
                )
                if state != self._last_emitted and self._out is not None:
                    self._last_emitted = state
                    glyph = self._FRAMES[self._tick % len(self._FRAMES)]
                    emit = self._format_locked(glyph)
            if emit is not None:
                self._out(emit)

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
