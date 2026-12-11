"""S136-01: минимальный исполнимый профиль — эталон достаточности агентского цикла.

Профиль намеренно меньше всего остального харнесса:

* **одно JSON-действие за ход** — ответ модели либо ровно один объект
  ``{"action": ..., "params": {...}}``, либо это ошибка протокола (никакого ремонта,
  нескольких действий или текстовых эвристик);
* **линейная история** — ``system``, ``user``, затем строгое чередование
  ``assistant`` (сырой ответ) и ``user`` (наблюдение инструмента); без ролей tool,
  компакции, чекпоинтов и сессий;
* **лимиты только ``steps`` и ``seconds``** (A20): токены/деньги/КБ не участвуют;
* **без sidecar/distributed/desktop/TUI/skills/spawn**: продуктовые плоскости не
  импортируются и не достигаются — действие вне ``MINIMAL_ACTIONS`` отклоняется.

Модуль — эталон того, что цикл задачи выполним без продуктовых слоёв. Если он
перестал завершать задачу на фейковой модели, «минимальная достаточность» сломана.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from harness.actions import Action, ProtocolError, validate
from harness.atomic_write import atomic_write_text
from harness.limits import finite_limit

PROFILE_NAME = "minimal"
# S136-01: только то, что нужно, чтобы прочитать вход, записать результат и закончить.
MINIMAL_ACTIONS = frozenset({"read", "write", "finish"})
MINIMAL_STATUSES = ("finished", "steps_exhausted", "seconds_exhausted", "protocol_error", "model_error")
MINIMAL_SYSTEM_PROMPT = (
    "Ты — минимальный агент. Отвечай ровно одним JSON-объектом без markdown: "
    '{"action": "<read|write|finish>", "params": {...}}. '
    "read: {\"path\": \"относительный путь\"}; write: {\"path\": ..., \"content\": ...}; "
    "finish: {\"summary\": \"...\"}. Одно действие за ход, ничего кроме JSON."
)
_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.IGNORECASE | re.DOTALL)
_THINK = re.compile(r"^(?:\s*<think>.*?</think>)+", re.IGNORECASE | re.DOTALL)


class MinimalModel(Protocol):
    """То, что профилю нужно от модели: один вызов — один ответ с текстом."""

    def complete(self, messages: list[dict[str, str]]) -> Any: ...


@dataclass(frozen=True)
class MinimalLimits:
    """A20: единственные бюджеты профиля — шаги и секунды; ничего больше нет."""

    steps: int = 40
    seconds: float = 900.0

    def __post_init__(self) -> None:
        if isinstance(self.steps, bool) or not isinstance(self.steps, int) or self.steps < 1:
            raise ValueError("minimal: steps должен быть целым >= 1")
        if not finite_limit(self.seconds) or float(self.seconds) <= 0:
            raise ValueError("minimal: seconds должен быть конечным числом > 0")


@dataclass(frozen=True)
class MinimalResult:
    status: str
    summary: str
    steps: int
    elapsed_s: float
    exit_code: int

    @property
    def finished(self) -> bool:
        return self.status == "finished"


def parse_minimal_action(text: str) -> Action:
    """Ровно один JSON-объект ``action/params``; всё остальное — ошибка протокола."""
    raw = _THINK.sub("", text or "").strip()
    fenced = _FENCE.fullmatch(raw)
    if fenced:
        raw = fenced.group(1)
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        raise ProtocolError("минимальный профиль: ответ не является одним JSON-объектом", code="invalid_json") from None
    if not isinstance(data, dict):
        raise ProtocolError("минимальный профиль: ожидался JSON-объект", code="invalid_schema")
    extra = sorted(set(data) - {"action", "params"})
    if extra:
        raise ProtocolError(f"минимальный профиль: лишние поля {', '.join(extra)}", code="invalid_schema")
    action_type = data.get("action")
    params = data.get("params", {})
    if not isinstance(action_type, str) or not isinstance(params, dict):
        raise ProtocolError("минимальный профиль: нужны строковый action и объект params", code="invalid_schema")
    if action_type not in MINIMAL_ACTIONS:
        raise ProtocolError(
            f"минимальный профиль: действие {action_type!r} недоступно; разрешены {', '.join(sorted(MINIMAL_ACTIONS))}",
            code="unsupported_action",
        )
    return validate(action_type, params)


class MinimalAgent:
    """Линейный цикл: один вызов модели — одно действие — одно наблюдение."""

    def __init__(self, model: MinimalModel, workspace: str | Path, *, limits: MinimalLimits | None = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.model = model
        self.workspace = Path(workspace).resolve()
        self.limits = limits or MinimalLimits()
        self.clock = clock
        self.history: list[dict[str, str]] = []

    def run(self, goal: str) -> MinimalResult:
        started = self.clock()
        self.history = [
            {"role": "system", "content": MINIMAL_SYSTEM_PROMPT},
            {"role": "user", "content": f"Задача: {goal}"},
        ]
        self.steps = 0
        while True:
            elapsed = self.clock() - started
            if self.steps >= self.limits.steps:
                return self._result("steps_exhausted", f"исчерпан лимит шагов ({self.limits.steps})", elapsed)
            if elapsed >= float(self.limits.seconds):
                return self._result("seconds_exhausted", f"исчерпан лимит времени ({float(self.limits.seconds):g} с)", elapsed)
            self.steps += 1
            try:
                reply = self.model.complete([dict(message) for message in self.history])
            except Exception as exc:  # noqa: BLE001 — сбой модели не должен ронять эталонный профиль
                return self._result("model_error", f"модель не ответила: {type(exc).__name__}", elapsed)
            text = self._reply_text(reply)
            # S136-01: сырой ответ — часть линейной истории; наблюдение идёт следующим user-ходом.
            self.history.append({"role": "assistant", "content": text})
            try:
                action = parse_minimal_action(text)
                observation, done = self._execute(action)
            except ProtocolError as exc:
                return self._result("protocol_error", str(exc), elapsed)
            if done:
                return self._result("finished", str(action.params.get("summary") or ""), elapsed)
            self.history.append({"role": "user", "content": observation})

    # --- исполнение трёх действий ---
    def _execute(self, action: Action) -> tuple[str, bool]:
        if action.type == "read":
            target = self._inside(action.params["path"])
            try:
                return target.read_text(encoding="utf-8", errors="replace"), False
            except OSError as exc:
                return f"ошибка чтения {action.params['path']}: {type(exc).__name__}", False
        if action.type == "write":
            target = self._inside(action.params["path"])
            content = action.params["content"]
            if not isinstance(content, str):
                raise ProtocolError("write: content должен быть строкой", code="invalid_schema")
            try:
                atomic_write_text(target, content, workspace=self.workspace, create_parents=True)
            except OSError as exc:
                return f"ошибка записи {action.params['path']}: {type(exc).__name__}", False
            return f"записано {len(content)} символов в {action.params['path']}", False
        # finish
        return "", True

    def _inside(self, raw: Any) -> Path:
        """Только относительный путь внутри рабочей папки; выход за неё — ошибка протокола."""
        if not isinstance(raw, str) or not raw.strip():
            raise ProtocolError("путь: нужна непустая строка", code="invalid_schema")
        candidate = Path(raw)
        if candidate.is_absolute():
            raise ProtocolError("путь: минимальный профиль принимает только относительные пути", code="path_escape")
        target = (self.workspace / candidate).resolve()
        if target != self.workspace and self.workspace not in target.parents:
            raise ProtocolError("путь: выход за рабочую папку запрещён", code="path_escape")
        return target

    @staticmethod
    def _reply_text(reply: Any) -> str:
        text = getattr(reply, "text", reply)
        return text if isinstance(text, str) else ""

    def _result(self, status: str, summary: str, elapsed: float) -> MinimalResult:
        return MinimalResult(status=status, summary=summary, steps=self.steps, elapsed_s=round(max(0.0, elapsed), 6),
                             exit_code=0 if status == "finished" else 1)
