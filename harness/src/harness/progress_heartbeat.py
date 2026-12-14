"""Краткий прогресс-отчёт во время долгой задачи: что делаю и зачем.

Доставка в чат — через ``Notifier``, в панель — записью ``progress_heartbeat``
в журнал сессии (оттуда его читает observer). Частота ограничена одним
сообщением на интервал (по умолчанию ~10 минут). Долгое неизменное действие
можно подтверждать на каждом интервале, не выдавая его за новый шаг.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from .safety import redact

DEFAULT_INTERVAL_S = 600.0
MAX_WHAT_CHARS = 160
MAX_WHY_CHARS = 160
MAX_TEXT_CHARS = 700

# H08-S08-02: deterministic two-tier worker idle classifier thresholds.
IDLE_WARN_SECONDS: float = 120.0
IDLE_STALLED_SECONDS: float = 600.0
IDLE_STATE_ACTIVE: str = "active"
IDLE_STATE_WARNING: str = "warning"
IDLE_STATE_STALLED: str = "stalled"


@dataclass(frozen=True)
class Heartbeat:
    """Одно короткое сообщение; ``text`` — то, что уходит в чат, ``record`` — в панель."""

    step: int
    elapsed_s: float
    what: str
    why: str = ""
    usd: float | None = None
    phase: str = ""
    model: str = ""
    attempt: int = 1
    delivered: bool | None = None

    @property
    def text(self) -> str:
        minutes = int(self.elapsed_s // 60)
        span = f"{minutes} мин в задаче" if minutes else "меньше минуты в задаче"
        lines = [f"harness: прогресс · шаг {self.step} · {span}", f"что делаю: {self.what}"]
        if self.why:
            lines.append(f"зачем: {self.why}")
        return "\n".join(lines)[:MAX_TEXT_CHARS]

    def record(self, agent: str = "root") -> dict[str, object]:
        return {
            "kind": "progress_heartbeat", "agent": agent, "step": self.step,
            "elapsed_s": round(self.elapsed_s, 3), "what": self.what, "why": self.why,
            "usd": self.usd, "phase": self.phase, "model": self.model,
            "attempt": self.attempt, "delivered": self.delivered,
        }


def _short(value: str, limit: int) -> str:
    clean = " ".join(redact(str(value)).split())
    return clean[: limit - 1].rstrip() + "…" if len(clean) > limit else clean


class ProgressHeartbeat:
    """Один пульс на интервал. ``interval_s=None`` выключает отправку полностью.

    ``emitted``/``skipped``/``last`` — наблюдаемые счётчики для тестов и панели;
    состояние меняется до публикации, поэтому сбой получателя не вызывает лавины повторов.
    """

    def __init__(self, publish: Callable[[Heartbeat], None], *,
                 interval_s: float | None = DEFAULT_INTERVAL_S,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if interval_s is not None and (isinstance(interval_s, bool) or not isinstance(interval_s, int | float)
                                        or not 0 < interval_s <= threading.TIMEOUT_MAX or not math.isfinite(interval_s)):
            raise ValueError("heartbeat interval_s: нужно положительное число или None")
        self._publish, self._interval_s, self._clock = publish, interval_s, clock
        self._last_at = clock()
        self._last: Heartbeat | None = None
        self._lock = threading.Lock()
        self.emitted = 0
        self.skipped = 0

    @property
    def interval_s(self) -> float | None:
        return self._interval_s

    @property
    def last(self) -> Heartbeat | None:
        return self._last

    def due(self, now: float | None = None) -> bool:
        at = self._clock() if now is None else now
        return self._interval_s is not None and at >= self._last_at + self._interval_s

    def wait_and_tick(self, stop: threading.Event, tick: Callable[[], None]) -> None:
        interval = self._interval_s
        if interval is None:
            return
        while not stop.is_set():
            remaining = self._last_at + interval - self._clock()
            if remaining <= 0:
                tick()
                remaining = self._last_at + interval - self._clock()
            # A foreground tick may still be publishing. Don't spin or queue missed pulses.
            if stop.wait(min(remaining if remaining > 0 else interval, threading.TIMEOUT_MAX)):
                return

    def maybe_emit(self, what: str, why: str = "", *, step: int = 0, elapsed_s: float = 0.0,
                    now: float | None = None, repeat: bool = False) -> bool:
        """Отправить пульс, если прошёл интервал; `repeat` подтверждает неизменную активность.

        ``True`` — сообщение отправлено. Повтор того же текста и пустой ``what``
        не отправляются. Повтор без `repeat` перезаводит отсчёт интервала.
        """
        at = self._clock() if now is None else now
        if not self.due(at) or not self._lock.acquire(blocking=False):
            return False
        try:
            if not self.due(at):
                return False
            what, why = _short(what, MAX_WHAT_CHARS), _short(why, MAX_WHY_CHARS)
            if not what:
                return False
            pulse = Heartbeat(max(0, int(step)), max(0.0, float(elapsed_s)), what, why)
            self._last_at = at
            if not repeat and self._last is not None and (pulse.what, pulse.why) == (self._last.what, self._last.why):
                self.skipped += 1
                return False
            self._last = pulse
            self.emitted += 1
            self._publish(pulse)
            return True
        finally:
            self._lock.release()


def _validate_threshold(value: float, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number")
    return float(value)


@dataclass(frozen=True)
class IdleStatus:
    """Deterministic snapshot from `WorkerIdleClassifier` (`H08-S08-02`)."""

    state: str
    idle_seconds: float
    sticky_stalled: bool
    warn_seconds: float = IDLE_WARN_SECONDS
    stalled_seconds: float = IDLE_STALLED_SECONDS
    last_progress_at: float = 0.0
    checked_at: float = 0.0
    stalled_since: float | None = None
    progress_events: int = 0

    def to_dict(self) -> dict[str, object]:
        return {
            "state": self.state,
            "idle_seconds": round(self.idle_seconds, 3),
            "sticky_stalled": self.sticky_stalled,
            "warn_seconds": self.warn_seconds,
            "stalled_seconds": self.stalled_seconds,
            "last_progress_at": self.last_progress_at,
            "checked_at": self.checked_at,
            "stalled_since": self.stalled_since,
            "progress_events": self.progress_events,
        }


class WorkerIdleClassifier:
    """Two-tier deterministic worker idle classifier (`H08-S08-02`).

    - ``< warn_seconds`` (default 120s) without events -> ``"active"``
    - ``>= warn_seconds`` and ``< stalled_seconds`` (default 600s) -> ``"warning"``
    - ``>= stalled_seconds`` -> sticky ``"stalled"``, cleared ONLY by ``record_progress()``.
    """

    def __init__(
        self,
        *,
        warn_seconds: float = IDLE_WARN_SECONDS,
        stalled_seconds: float = IDLE_STALLED_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        warn = _validate_threshold(warn_seconds, "warn_seconds")
        stalled = _validate_threshold(stalled_seconds, "stalled_seconds")
        if warn >= stalled:
            raise ValueError("warn_seconds must be strictly less than stalled_seconds")
        self._warn_seconds = warn
        self._stalled_seconds = stalled
        self._clock = clock
        self._lock = threading.Lock()
        self._last_progress_at = float(clock())
        self._stalled = False
        self._stalled_since: float | None = None
        self._progress_events = 0

    @property
    def warn_seconds(self) -> float:
        return self._warn_seconds

    @property
    def stalled_seconds(self) -> float:
        return self._stalled_seconds

    @property
    def is_stalled(self) -> bool:
        with self._lock:
            return self._stalled

    @property
    def progress_events(self) -> int:
        with self._lock:
            return self._progress_events

    def record_progress(self, now: float | None = None) -> IdleStatus:
        """Record a new progress event, resetting idle time and clearing sticky `stalled`."""
        with self._lock:
            at = float(self._clock() if now is None else now)
            self._last_progress_at = at
            self._stalled = False
            self._stalled_since = None
            self._progress_events += 1
            return IdleStatus(
                state=IDLE_STATE_ACTIVE,
                idle_seconds=0.0,
                sticky_stalled=False,
                warn_seconds=self._warn_seconds,
                stalled_seconds=self._stalled_seconds,
                last_progress_at=self._last_progress_at,
                checked_at=at,
                stalled_since=None,
                progress_events=self._progress_events,
            )

    def classify(self, now: float | None = None) -> IdleStatus:
        """Return the current `IdleStatus` without clearing sticky `stalled`."""
        with self._lock:
            at = float(self._clock() if now is None else now)
            idle = max(0.0, at - self._last_progress_at)
            if self._stalled:
                state = IDLE_STATE_STALLED
            elif idle >= self._stalled_seconds:
                self._stalled = True
                self._stalled_since = at
                state = IDLE_STATE_STALLED
            elif idle >= self._warn_seconds:
                state = IDLE_STATE_WARNING
            else:
                state = IDLE_STATE_ACTIVE
            return IdleStatus(
                state=state,
                idle_seconds=idle,
                sticky_stalled=self._stalled,
                warn_seconds=self._warn_seconds,
                stalled_seconds=self._stalled_seconds,
                last_progress_at=self._last_progress_at,
                checked_at=at,
                stalled_since=self._stalled_since,
                progress_events=self._progress_events,
            )

    def status(self, now: float | None = None) -> IdleStatus:
        """Alias for `classify(now=now)`."""
        return self.classify(now=now)

    def snapshot(self, now: float | None = None) -> dict[str, object]:
        """Return a JSON-serializable snapshot dictionary of current idle state."""
        return self.classify(now=now).to_dict()
