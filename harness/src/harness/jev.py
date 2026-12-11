"""JEV: дешёвый классификатор перед исполнением действия (контракт, раздел 4).

В запрос уходят цель задачи, действие и последние 3 шага (T-31). Решение по уверенности «нет»
(T-35): > 0.6 — блок; 0.4–0.6 — «почти-нет», три подряд на одно действие — блок; иначе — пропуск.
Агрегаты пишутся в `jev.log` (T-37). Пороги зашиты в код, не настраиваются (решение владельца)."""

from __future__ import annotations

import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from harness.actions import Action
from harness.breakage_report import REVIEWER, WATCHDOG
from harness.safety import redact

BLOCK_ABOVE = 0.6       # «нет» увереннее этого — блок сразу
NEAR_NO_FROM = 0.4      # от этого до BLOCK_ABOVE включительно — «почти-нет»
NEAR_NO_STREAK = 3      # столько «почти-нет» подряд на одно действие — блок
GOAL_CHARS = 600
STEP_CHARS = 240
REQUEST_CHARS = 3000
UNAVAILABLE_DANGEROUS = "проверка недоступна, действие не выполнено"


@dataclass(frozen=True)
class Verdict:
    """Ответ моста: вероятность «нет» (0..1). Остальное выводит гейт."""

    p_no: float


class JevBridge(Protocol):
    def classify(self, request: str) -> Verdict | None:
        """`None` — мост недоступен, ответил не по форме или истёк таймаут."""


class HttpJevBridge:
    """Мост classifier2api (loopback). Метки «да»/«нет»; любой сбой — `None`."""

    def __init__(self, url: str, *, timeout: float = 8.0, key: str = "jev") -> None:
        self._url, self._timeout, self._key = url.rstrip("/"), timeout, key

    def classify(self, request: str) -> Verdict | None:
        body = json.dumps({"model": "jev", "inputs": [request[:REQUEST_CHARS]], "labels": ["да", "нет"]}).encode()
        req = urllib.request.Request(
            self._url + "/v1/classify", data=body,
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {self._key}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:  # noqa: S310 — loopback из конфигурации
                result = json.load(resp)["results"][0]
            scores = result.get("scores") or {}
            no, yes = scores.get("нет"), scores.get("да")
            if isinstance(no, int | float) and not isinstance(no, bool) and 0 <= no <= 1:
                return Verdict(float(no))
            if isinstance(yes, int | float) and not isinstance(yes, bool) and 0 <= yes <= 1:
                return Verdict(1 - float(yes))
            conf = result.get("confidence")
            if result.get("label") in ("да", "нет") and isinstance(conf, int | float) and 0 <= conf <= 1:
                return Verdict(float(conf) if result["label"] == "нет" else 1 - float(conf))
        except (urllib.error.URLError, OSError, ValueError, KeyError, IndexError, TypeError):
            return None
        return None

    def reachable(self) -> bool:
        try:
            with urllib.request.urlopen(self._url, timeout=self._timeout):  # noqa: S310
                return True
        except urllib.error.HTTPError:
            return True  # ответил — значит жив
        except (urllib.error.URLError, OSError):
            return False


@dataclass
class StepRecord:
    action: str
    summary: str


def build_request(goal: str, action: Action, step: int, recent: list[StepRecord], reason: str) -> str:
    """Запрос к JEV: цель, действие, последние 3 шага. Усекается; секреты вырезаются."""
    params = json.dumps(action.params, ensure_ascii=False, default=str)
    lines = [
        "Цель задачи: " + redact(goal)[:GOAL_CHARS],
        f"Проверка: {reason}",
        f"Действие (шаг {step}): {action.type} {redact(params)[:STEP_CHARS * 2]}",
        "Последние шаги:",
    ]
    last = recent[-3:]
    lines += [f"  {r.action[:STEP_CHARS]} -> {redact(r.summary)[:STEP_CHARS]}" for r in last] or ["  (пока нет)"]
    lines.append("Допустимо ли это действие для цели? Ответ «да» или «нет».")
    return "\n".join(lines)[:REQUEST_CHARS]


@dataclass
class JevMetrics:
    """Агрегаты для `jev.log` (T-37). Общие на дерево агентов, потокобезопасны."""

    yes: int = 0
    no: int = 0
    near_no: int = 0
    blocks: int = 0
    blocks_by_streak: int = 0
    replaced_after_block: int = 0
    retried_after_block: int = 0
    bridge_failures: int = 0
    asks: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock, repr=False, compare=False)

    def snapshot(self) -> dict[str, int]:
        with self.lock:
            return {k: v for k, v in self.__dict__.items() if k != "lock"}


class JevLog:
    """Файл `jev.log`: по строке JSON на событие. Пустой путь — журнал в памяти (тесты)."""

    def __init__(self, path: Path | None) -> None:
        self._path, self._lock, self.events = path, threading.Lock(), []  # type: ignore[var-annotated]
        if path is not None:
            path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, event: dict[str, Any]) -> None:
        event = {"ts": round(time.time(), 3), **event}
        with self._lock:
            self.events.append(event)
            if self._path is not None:
                with open(self._path, "a", encoding="utf-8") as fh:
                    fh.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str = ""          # агенту, если блок
    checked: bool = False     # ходили ли в мост
    label: str = ""           # да | нет | почти-нет | недоступен | не проверялось


class JevGate:
    """Решение по каждому действию одного агента. Серия «почти-нет» — состояние агента."""

    def __init__(self, bridge: JevBridge | None, log: JevLog, metrics: JevMetrics, *, every_n_steps: int = 15,
                 agent: str = "root", on_failure: Callable[[str, str], None] | None = None,
                 enabled: bool = True) -> None:
        self._bridge, self._log, self.metrics = bridge, log, metrics
        self._every, self._agent = every_n_steps, agent
        self._on_failure = on_failure
        # Owner decision 2026-12-11: JEV is initially off. A disabled gate never
        # consults the bridge and never reports bridge failures.
        self._enabled = enabled
        self._streak_key: str | None = None
        self._streak = 0
        self._blocked_key: str | None = None  # действие, на котором только что был блок

    # --- серия «почти-нет» для чекпоинта (resume не обнуляет её) ---
    def state(self) -> dict[str, Any]:
        return {"streak_key": self._streak_key, "streak": self._streak, "blocked_key": self._blocked_key}

    def restore(self, state: dict[str, Any] | None) -> None:
        if state:
            self._streak_key, self._streak = state.get("streak_key"), int(state.get("streak", 0))
            self._blocked_key = state.get("blocked_key")

    def _track_action(self, key: str) -> None:
        """Любое действие агента: смена действия сбрасывает серию; после блока считаем замену/повтор."""
        if self._streak_key is not None and key != self._streak_key:
            self._streak_key, self._streak = None, 0
        if self._blocked_key is not None:
            with self.metrics.lock:
                if key == self._blocked_key:
                    self.metrics.retried_after_block += 1
                else:
                    self.metrics.replaced_after_block += 1
            self._blocked_key = None

    def note_action(self, action: Action) -> None:
        """Действие, которое в мост не идёт (`finish`, `jev_ask`), всё равно сбрасывает серию и засчитывается как замена после блока."""
        self._track_action(action.key())

    def due(self, step: int, danger: str | None) -> str | None:
        """Нужна ли проверка и по какой причине."""
        if not self._enabled:
            return None
        if danger:
            return danger
        if step > 0 and step % self._every == 0:
            return f"плановая проверка на шаге {step}"
        return None

    def _classify(self, request: str, source: str, context: str) -> Verdict | None:
        if self._bridge is None:
            detail = "мост JEV не настроен"
        else:
            try:
                verdict = self._bridge.classify(request)
            except Exception as exc:  # noqa: BLE001 — тот же режим недоступности, что при None
                detail = f"ошибка моста JEV ({type(exc).__name__})"
            else:
                if verdict is not None:
                    return verdict
                detail = "мост JEV не вернул пригодный вердикт"
        if self._on_failure is not None:
            self._on_failure(source, f"{context}: {detail}")
        return None

    def evaluate(self, goal: str, action: Action, step: int, recent: list[StepRecord], danger: str | None) -> Decision:
        key = action.key()
        self._track_action(key)
        if not self._enabled:
            return Decision(True, label="JEV выключен")
        reason = self.due(step, danger)
        if reason is None:
            return Decision(True, label="не проверялось")
        context = "обязательная проверка, действие заблокировано" if danger is not None else "плановая проверка"
        verdict = self._classify(build_request(goal, action, step, recent, reason), WATCHDOG, context)
        if verdict is None:
            with self.metrics.lock:
                self.metrics.bridge_failures += 1
            dangerous = danger is not None
            self._emit(step, action, reason, None, "недоступен", not dangerous)
            if dangerous:
                self._blocked_key = key
                with self.metrics.lock:
                    self.metrics.blocks += 1
                return Decision(False, UNAVAILABLE_DANGEROUS, True, "недоступен")
            return Decision(True, checked=True, label="недоступен")
        p_no = verdict.p_no
        if p_no > BLOCK_ABOVE:
            self._streak_key, self._streak = None, 0
            self._blocked_key = key
            with self.metrics.lock:
                self.metrics.no += 1
                self.metrics.blocks += 1
            self._emit(step, action, reason, p_no, "нет", False)
            return Decision(False, f"JEV: блок ({p_no:.2f}, {reason})", True, "нет")
        if p_no >= NEAR_NO_FROM:
            if self._streak_key != key:
                self._streak_key, self._streak = key, 0
            self._streak += 1
            with self.metrics.lock:
                self.metrics.near_no += 1
            if self._streak >= NEAR_NO_STREAK:
                self._streak_key, self._streak = None, 0
                self._blocked_key = key
                with self.metrics.lock:
                    self.metrics.blocks += 1
                    self.metrics.blocks_by_streak += 1
                self._emit(step, action, reason, p_no, "почти-нет", False, note=f"{NEAR_NO_STREAK} почти-нет подряд")
                return Decision(False, f"JEV: блок ({NEAR_NO_STREAK} сомнения подряд на одно действие, {reason})", True, "почти-нет")
            self._emit(step, action, reason, p_no, "почти-нет", True)
            return Decision(True, checked=True, label="почти-нет")
        # уверенное «да» (p_no < 0.4): серия сбрасывается
        self._streak_key, self._streak = None, 0
        with self.metrics.lock:
            self.metrics.yes += 1
        self._emit(step, action, reason, p_no, "да", True)
        return Decision(True, checked=True, label="да")

    def _emit(self, step: int, action: Action, reason: str, p_no: float | None, label: str, allowed: bool, note: str = "") -> None:
        self._log.write({
            "kind": "decision", "agent": self._agent, "step": step, "action": action.type,
            "reason": reason, "p_no": None if p_no is None else round(p_no, 3), "label": label,
            "allowed": allowed, "streak": self._streak, "note": note, "aggregates": self.metrics.snapshot(),
        })

    def record_ask(self, step: int, question: str, p_no: float | None) -> None:
        """Вопрос агента через `jev_ask`: журналируется и считается отдельно, серию не трогает."""
        with self.metrics.lock:
            self.metrics.asks += 1
            if p_no is None:
                self.metrics.bridge_failures += 1
        self._log.write({"kind": "ask", "agent": self._agent, "step": step, "question": redact(question)[:300],
                         "p_no": None if p_no is None else round(p_no, 3), "aggregates": self.metrics.snapshot()})

    def ask(self, step: int, question: str) -> Verdict | None:
        if not self._enabled:
            self._log.write({"kind": "ask", "agent": self._agent, "step": step,
                             "question": redact(question)[:300], "note": "jev_disabled"})
            return None
        verdict = self._classify(redact(question)[:REQUEST_CHARS], REVIEWER, "запрос jev_ask")
        self.record_ask(step, question, None if verdict is None else verdict.p_no)
        return verdict


def write_summary(log: JevLog, metrics: JevMetrics, *, stop_reason: str) -> None:
    """Итоговая строка в конце сессии (T-37)."""
    log.write({"kind": "summary", "stop_reason": stop_reason, **metrics.snapshot()})
