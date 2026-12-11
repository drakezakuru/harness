"""Actionable breakage reports for the harness watchdogs and reviewers.

A breakage is never silent: a watchdog/reviewer that fails must publish a report
with three mandatory parts — ``cause`` (причина), ``detail`` (деталь) and
``action`` (действие). Reports go to the owner chat through ``Notifier.send``
(timeout already lives in the notifier) and into the session journal, from where
the panel observer reads them. Each report is delivered at most once per key
(idempotency); a failed chat delivery is recorded in the journal instead of
being swallowed.

The module is pure: time, sinks and sleeps are injected, no network or DB calls.
"""

from __future__ import annotations

import logging
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from harness.safety import redact

WATCHDOG = "watchdog"
REVIEWER = "reviewer"
UNKNOWN_SOURCE = "unknown"

MAX_CAUSE_CHARS = 200
MAX_DETAIL_CHARS = 1000
MAX_ACTION_CHARS = 300
MAX_TEXT_CHARS = 1200
MAX_SEEN = 512
DEFAULT_RETRIES = 2
_LOG = logging.getLogger(__name__)

PLACEHOLDER_CAUSE = "причина не указана: поломка без диагноза"
PLACEHOLDER_DETAIL = "деталь не предоставлена: смотри журнал сессии"
PLACEHOLDER_ACTION = "проверить журнал сессии, выявить причину и повторить операцию вручную"

DEFAULT_ACTION_BY_SOURCE = {
    WATCHDOG: PLACEHOLDER_ACTION,
    REVIEWER: "перечитать кандидата и повторить ревью на другой модели; если повторится — доложить владельцу",
}

ACTIONS_BY_REASON = {
    "model_error": "проверить доступность модели и повторить задачу через harness run --resume",
    "crash": "прочитать журнал сессии, устранить причину падения и повторить задачу",
    "protocol_errors": "исправить протокол ответа модели (ровно одно JSON-действие) и повторить",
    "tool_timeouts": "проверить доступность инструмента (сеть, браузер, MCP) и повторить задачу через harness run --resume",
    "hard_usd": "пересмотреть жёсткий потолок расхода и перезапустить с новыми лимитами",
    "steps": "пересмотреть лимит шагов и перезапустить с новыми лимитами",
    "minutes": "пересмотреть лимит времени и перезапустить с новыми лимитами",
    "usd": "пересмотреть бюджет и перезапустить с новыми лимитами",
    "failed": "прочитать журнал ребёнка, устранить причину и повторить задачу",
    "partial": "проверить ограничения ребёнка и повторить задачу в полном объёме",
    "stop_check_failed": "проверить канал STOP и состояние аренды; возобновлять запуск только после восстановления проверки",
    "jev_unavailable": "проверить настройки, доступность и формат ответа JEV; повторить проверку после восстановления",
}


def action_for(reason: str) -> str:
    """Actionable действие по коду поломки; неизвестный код получает общий повторимый маршрут."""
    return ACTIONS_BY_REASON.get(str(reason).strip(), PLACEHOLDER_ACTION)


def _clean(value: Any, fallback: str, limit: int) -> str:
    """Вырезать секреты, сжать пробелы, усечь; пустое значение заменить явной заглушкой.

    Пустая причина/деталь/действие недопустимы: отчёт обязан оставаться
    actionable и видимым, даже если источник поломки не смог ничего сообщить.
    """
    text = " ".join(redact(str(value) if value is not None else "").split())
    if not text:
        text = fallback
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return text


@dataclass(frozen=True)
class BreakageReport:
    """Одно уведомление о поломке: причина + деталь + действие (все три обязательны)."""

    source: str
    cause: str
    detail: str
    action: str
    step: int = 0
    session: str = ""

    @classmethod
    def build(cls, source: Any, cause: Any, detail: Any, action: Any = "", *, step: int = 0,
              session: str = "") -> BreakageReport:
        who = " ".join(str(source or "").split()) or UNKNOWN_SOURCE
        act = _clean(action, DEFAULT_ACTION_BY_SOURCE.get(who, PLACEHOLDER_ACTION), MAX_ACTION_CHARS)
        return cls(
            source=who[:80],
            cause=_clean(cause, PLACEHOLDER_CAUSE, MAX_CAUSE_CHARS),
            detail=_clean(detail, PLACEHOLDER_DETAIL, MAX_DETAIL_CHARS),
            action=act,
            step=max(0, int(step)),
            session=str(session)[:80],
        )

    @classmethod
    def from_exception(cls, source: Any, exc: BaseException, action: Any = "", *, step: int = 0,
                       session: str = "") -> BreakageReport:
        """Поломка в ``guard``: причина — тип исключения, деталь — его текст (секреты вырезаны)."""
        return cls.build(source, type(exc).__name__, str(exc), action, step=step, session=session)

    @property
    def identity(self) -> tuple[str, ...]:
        return (self.source, self.cause, self.detail, self.action)

    @property
    def text(self) -> str:
        lines = [f"harness: поломка · {self.source}", f"причина: {self.cause}"]
        if self.session:
            lines.insert(1, f"сессия: {self.session}")
        head = "\n".join(lines) + "\nдеталь: "
        tail = f"\nдействие: {self.action}"
        room = MAX_TEXT_CHARS - len(head) - len(tail)
        detail = self.detail if len(self.detail) <= room else self.detail[:room - 1].rstrip() + "…"
        return head + detail + tail

    def record(self, agent: str = "root") -> dict[str, Any]:
        """Строка ``session.jsonl``: наблюдаема панелью, без тел инструментов и секретов."""
        return {
            "kind": "breakage_report", "agent": str(agent or "root")[:80], "source": self.source,
            "cause": self.cause, "detail": self.detail, "action": self.action,
            "step": self.step, "session": self.session,
        }


class BreakageReporter:
    """Публикует отчёты поломок в чат и журнал сессии, не роняя запуск.

    ``publish(text) -> bool`` — ``Notifier.send`` (таймаут внутри), ``False``
    считается сбоем доставки и влечёт повтор. ``journal(record)`` — запись в
    ``session.jsonl``. Оба получателя не бросают исключения наружу: сбой
    настроенного получателя фиксируется в счётчике ``delivery_failures``.
    Без publisher запись о поломке остаётся в журнале с ``delivered=False``.
    """

    def __init__(self, publish: Callable[[str], bool] | None, journal: Callable[[Mapping[str, Any]], None] | None,
                 *, retries: int = DEFAULT_RETRIES, max_seen: int = MAX_SEEN,
                 sleep: Callable[[float], None] = time.sleep) -> None:
        if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
            raise ValueError("retries: неотрицательное целое число")
        if isinstance(max_seen, bool) or not isinstance(max_seen, int) or max_seen <= 0:
            raise ValueError("max_seen: положительное целое число")
        self._publish, self._journal, self._retries = publish, journal, retries
        self._sleep = sleep
        self._seen: OrderedDict[tuple[str, ...], None] = OrderedDict()
        self._max_seen = max_seen
        self._lock = threading.Lock()
        self.emitted = 0
        self.duplicates = 0
        self.delivery_failures = 0
        self.last: BreakageReport | None = None
        self.last_delivery: dict[str, Any] | None = None

    def report(self, source: Any, cause: Any, detail: Any, action: Any = "", *, step: int = 0,
               session: str = "", agent: str = "root", key: Any | None = None) -> bool:
        """Опубликовать отчёт. ``True`` — новый отчёт, ``False`` — повтор уже известного."""
        report = BreakageReport.build(source, cause, detail, action, step=step, session=session)
        identity = (" ".join(str(key).split()),) if key is not None else report.identity
        with self._lock:
            if identity in self._seen:
                self._seen.move_to_end(identity)
                self.duplicates += 1
                return False
            self._seen[identity] = None
            while len(self._seen) > self._max_seen:
                self._seen.popitem(last=False)

        delivered = self._deliver(report)
        record = report.record(agent)
        record["delivered"] = delivered
        self._write(report, record)
        with self._lock:
            self.last, self.emitted = report, self.emitted + 1
            if self._publish is not None and not delivered:
                self.delivery_failures += 1
        return True

    def require(self, source: Any, ok: Any, cause: Any, detail: Any, action: Any = "", **kwargs: Any) -> bool:
        """Надзиратель/ревьюер либо работает, либо обязан сообщить о поломке."""
        if bool(ok):
            return True
        self.report(source, cause, detail, action, **kwargs)
        return False

    @contextmanager
    def guard(self, source: Any, action: Any = "", **kwargs: Any) -> Iterator[None]:
        """Любая поломка внутри блока превращается в отчёт; исключение не глотается."""
        try:
            yield
        except Exception as exc:
            self.report(source, type(exc).__name__, str(exc), action, **kwargs)
            raise

    def notify_delivery(self, text: str) -> dict[str, Any]:
        """Deliver notification with bounded retry/backoff and return delivery receipt."""
        if self._publish is None:
            receipt = {"attempts": 0, "delivered": False, "outcome": "no_publisher"}
            self.last_delivery = receipt
            return receipt
        attempts = 0
        unknown = False
        for attempt in range(self._retries + 1):
            attempts += 1
            unknown = False
            try:
                ok = bool(self._publish(text))
            except (TimeoutError, ConnectionError):
                ok = False
                unknown = True
            except Exception:  # noqa: BLE001 — текст исключения может содержать секрет; наружу не пускаем
                ok = False
            if ok:
                receipt = {"attempts": attempts, "delivered": True, "outcome": "delivered"}
                self.last_delivery = receipt
                return receipt
            if attempt < self._retries:
                self._sleep(min(0.5, 0.05 * (attempt + 1)))
        receipt = {
            "attempts": attempts,
            "delivered": False,
            "outcome": "unknown" if unknown else "failed",
        }
        self.last_delivery = receipt
        return receipt

    def _deliver(self, report: BreakageReport) -> bool:
        receipt = self.notify_delivery(report.text)
        return bool(receipt["delivered"])

    def _write(self, report: BreakageReport, record: Mapping[str, Any]) -> None:
        if self._journal is None:
            if not record["delivered"] or self._publish is None:
                _LOG.error("нет рабочего канала отчётов; проверить настройку журнала и доставки\n%s", report.text)
            return
        try:
            self._journal(dict(record))
        except Exception as exc:  # noqa: BLE001 — журнал не должен ронять запуск
            with self._lock:
                self.delivery_failures += 1
            _LOG.error("запись отчёта не удалась (%s); проверить доступность журнала сессии\n%s",
                       type(exc).__name__, report.text)


def wrap_exception(source: Any, exc: BaseException, action: Any = "") -> BreakageReport:
    """Короткая форма ``BreakageReport.from_exception`` без состояния сессии."""
    return BreakageReport.from_exception(source, exc, action)
