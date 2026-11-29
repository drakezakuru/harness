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

from harness.safety import redact

DEFAULT_INTERVAL_S = 600.0
MAX_WHAT_CHARS = 160
MAX_WHY_CHARS = 160
MAX_TEXT_CHARS = 700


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
