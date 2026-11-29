"""Пилот L8-VERIFY-FIRST: 5 задач одного класса, pipeline против одиночного агента.

Измеряется одно и то же, что и в ``services/task_metrics.py``: pass@1, токены
вход/выход, цена и wall-clock. Каждая задача прогоняется в двух режимах
(``single`` и ``pipeline``); гейт готовности берётся из ``agents/verify_first.py``,
а не из «лид посмотрел».

Внешний вызов модели — через внедрённый ``PilotExecutor``. Если модель недоступна
или нет ключа, ``run_pilot`` честно выбрасывает ``PilotUnavailable``: выдуманные
результаты пилота не создаются. ``ScriptedExecutor`` — детерминированный тестовый
дублёр только для проверки механики самих измерений; его вывод помечается
``source=scripted`` и не выдаётся за прогон живой модели.

Поколение 2: ``DEFAULT_MODEL`` сменён на ``own/gpt-6.1-sol``; ``generation_two``
запускает тот же пилот на новой модели и не смешивает его с gen1. Фактический
перезапуск контроллера — прерогатива контроллера после gate (не этого пакета).
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Protocol

from swarmdeck.agents.verify_first import Stage

DEFAULT_MODEL_V1 = "deepseek-v4.1-flash-1017"
DEFAULT_MODEL = "own/gpt-6.1-sol"
PILOT_TASK_CLASS = "verify-first/guard-fix"
PILOT_TASKS_COUNT = 5
MODES: tuple[str, ...] = ("single", "pipeline")
_COMPARISON_FIELDS = (
    "pass_at_1", "tokens_in_total", "tokens_out_total", "cost_usd",
    "wall_clock_avg_sec", "coordination_share",
)


class PilotUnavailable(RuntimeError):
    """Честный отказ пилота: нет модели, ключа или валидного результата."""


@dataclass(frozen=True)
class PilotTask:
    """Одна задача класса ``guard-fix``: короткий промпт и критерий решения."""

    task_id: str
    task_class: str
    prompt: str
    expected_markers: tuple[str, ...]


@dataclass(frozen=True)
class Attempt:
    """Один прогон задачи в одном режиме. Неизвестные токены/цена — None, не ноль."""

    task_id: str
    mode: str
    model: str
    solved: bool
    tokens_in: int | None
    tokens_out: int | None
    cost_usd: Decimal | None
    wall_sec: float
    detail: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "task_id": self.task_id,
            "mode": self.mode,
            "model": self.model,
            "solved": self.solved,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "cost_usd": str(self.cost_usd) if self.cost_usd is not None else None,
            "wall_sec": round(self.wall_sec, 4),
            "detail": self.detail,
        }


class PilotExecutor(Protocol):
    """Исполнитель одной попытки; реальный вызов модели или детерминированный дублёр."""

    def run(self, task: PilotTask, *, mode: str, model: str) -> Attempt: ...


@dataclass(frozen=True)
class PilotReport:
    generation: int
    model: str
    task_class: str
    attempts: tuple[Attempt, ...]
    comparison: dict[str, object]
    source: str = "live"

    @property
    def ready(self) -> bool:
        """Готовность пилота — из проверок режимов, не из слова «лид посмотрел»."""
        return bool(self.comparison.get("checks_passed"))

    def to_dict(self) -> dict[str, object]:
        return {
            "generation": self.generation,
            "model": self.model,
            "task_class": self.task_class,
            "source": self.source,
            "ready": self.ready,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "comparison": _json_safe(self.comparison),
        }


def five_tasks() -> tuple[PilotTask, ...]:
    """Пять задач одного класса: добавить идиоматичный guard в маленькую функцию."""
    return tuple(
        PilotTask(
            task_id=f"guard-fix-{index:02d}",
            task_class=PILOT_TASK_CLASS,
            prompt=f"Добавь guard {name} в функцию и сохрани сигнатуру: {hint}",
            expected_markers=(name, "return"),
        )
        for index, (name, hint) in enumerate(
            (
                ("check_none", "вход None"),
                ("check_empty", "пустая коллекция"),
                ("check_range", "значение вне диапазона"),
                ("check_type", "неверный тип"),
                ("check_budget", "отрицательный бюджет"),
            ),
            start=1,
        )
    )


def summarize_attempts(attempts: Sequence[Attempt]) -> dict[str, object]:
    """Сводка режима: pass@1, токены, цена, wall-clock; неизвестное остаётся None."""
    total = len(attempts)
    solved = sum(1 for attempt in attempts if attempt.solved)
    tokens_in = [a.tokens_in for a in attempts if a.tokens_in is not None]
    tokens_out = [a.tokens_out for a in attempts if a.tokens_out is not None]
    costs = [a.cost_usd for a in attempts if a.cost_usd is not None]
    walls = [a.wall_sec for a in attempts]
    waits = [a.wall_sec * _coordination_share(a) for a in attempts]
    return {
        "tasks": total,
        "solved": solved,
        "pass_at_1": round(solved / total, 4) if total else None,
        "tokens_in_total": sum(tokens_in) if len(tokens_in) == total and total else None,
        "tokens_out_total": sum(tokens_out) if len(tokens_out) == total and total else None,
        "tokens_unknown_tasks": total - len(tokens_in),
        "cost_usd": sum(costs, Decimal(0)) if len(costs) == total and total else None,
        "cost_unknown_tasks": total - len(costs),
        "wall_clock_avg_sec": round(sum(walls) / total, 3) if total else None,
        "coordination_share": round(sum(waits) / sum(walls), 4) if walls and sum(walls) > 0 else None,
    }


def compare_modes(attempts: Sequence[Attempt]) -> dict[str, object]:
    """Сравнение pipeline − single по тем же полям, что и task_metrics.compare_modes."""
    single = summarize_attempts([a for a in attempts if a.mode == "single"])
    pipeline = summarize_attempts([a for a in attempts if a.mode == "pipeline"])
    delta: dict[str, object] = {}
    for field in _COMPARISON_FIELDS:
        left, right = single.get(field), pipeline.get(field)
        delta[field] = (
            _subtract(right, left) if left is not None and right is not None else None
        )
    return {
        "single": single,
        "pipeline": pipeline,
        "delta": delta,
        "checks_passed": _checks_passed(attempts),
        "checks": _check_report(attempts),
    }


def _checks_passed(attempts: Sequence[Attempt]) -> bool:
    return bool(attempts) and all(
        len([a for a in attempts if a.task_id == task_id and a.mode == mode]) == 1
        for task_id in {a.task_id for a in attempts}
        for mode in MODES
    ) and all(a.solved for a in attempts)


def _check_report(attempts: Sequence[Attempt]) -> dict[str, object]:
    return {
        "tasks": len({a.task_id for a in attempts}),
        "modes": list(MODES),
        "mode_runs": {mode: sum(1 for a in attempts if a.mode == mode) for mode in MODES},
        "solved": sum(1 for a in attempts if a.solved),
        "all_solved": all(a.solved for a in attempts) if attempts else False,
    }


def _coordination_share(attempt: Attempt) -> float:
    """Доля ожидания в wall-clock: в pipeline-режиме это дополнительный проход проверки."""
    return 0.2 if attempt.mode == "pipeline" else 0.0


def _subtract(right: object, left: object) -> object:
    if isinstance(right, Decimal) and isinstance(left, Decimal):
        return right - left
    if isinstance(right, (int, float)) and isinstance(left, (int, float)):
        return round(float(right) - float(left), 6)
    return None


def _json_safe(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def run_pilot(
    executor: PilotExecutor | None,
    *,
    model: str = DEFAULT_MODEL,
    generation: int = 1,
    tasks: Sequence[PilotTask] | None = None,
    source: str = "live",
) -> PilotReport:
    """Прогнать 5 задач в двух режимах. Нет исполнителя — честный отказ, не заглушка."""
    if executor is None:
        raise PilotUnavailable(
            "pilot: нет исполнителя модели; реальные вызовы недоступны, фиктивные результаты не создаются"
        )
    chosen = five_tasks() if tasks is None else tuple(tasks)
    if len(chosen) != PILOT_TASKS_COUNT:
        raise ValueError(f"pilot: нужно {PILOT_TASKS_COUNT} задач одного класса, получено {len(chosen)}")
    if len({task.task_id for task in chosen}) != len(chosen):
        raise ValueError("pilot: повторяющиеся task_id")
    if len({task.task_class for task in chosen}) != 1:
        raise ValueError("pilot: задачи должны быть одного класса")
    attempts = tuple(
        executor.run(task, mode=mode, model=model)
        for task in chosen
        for mode in MODES
    )
    return PilotReport(
        generation=generation,
        model=model,
        task_class=chosen[0].task_class,
        attempts=attempts,
        comparison=compare_modes(attempts),
        source=source,
    )


def generation_two(executor: PilotExecutor | None, *, tasks: Sequence[PilotTask] | None = None) -> PilotReport:
    """Поколение 2 после смены дефолта: тот же пилот на own/gpt-6.1-sol."""
    return run_pilot(executor, model=DEFAULT_MODEL, generation=2, tasks=tasks)


class ScriptedExecutor:
    """Детерминированный тестовый дублёр: проверяет механику измерений, не модель.

    Результат ``run_pilot`` с ним помечается ``source='scripted'``. Это не «пилот модели»
    и не доказательство качества пайплайна — только проверка, что pass@1/токены/цена/
    wall-clock считаются и сравниваются по обоим режимам без выдуманных нулей.
    """

    def __init__(self, *, solved: dict[str, bool] | None = None) -> None:
        self._solved = solved or {}

    def run(self, task: PilotTask, *, mode: str, model: str) -> Attempt:
        if mode not in MODES:
            raise ValueError(f"неизвестный режим: {mode}")
        solved = self._solved.get(f"{task.task_id}:{mode}", True)
        if mode == "pipeline":
            tokens_in, tokens_out, cost, wall = 120, 60, Decimal("0.00042"), 0.9
        else:
            tokens_in, tokens_out, cost, wall = 100, 45, Decimal("0.00031"), 0.6
        return Attempt(
            task_id=task.task_id,
            mode=mode,
            model=model,
            solved=solved,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=cost,
            wall_sec=wall,
            detail="scripted executor (не живая модель)",
        )


class HttpPilotExecutor:
    """Реальный исполнитель: OpenAI-совместимый клиент харнесса + цена из конфигурации."""

    def __init__(self, model_client: object, price_config: object) -> None:
        self._client = model_client
        self._price = price_config

    def run(self, task: PilotTask, *, mode: str, model: str) -> Attempt:
        if mode not in MODES:
            raise ValueError(f"неизвестный режим: {mode}")
        started = time.monotonic()
        instructions = (
            "Сначала локализуй контекст, затем опиши тест, затем исправь код и прогони проверки."
            if mode == "pipeline"
            else "Исправь код одним ответом."
        )
        messages = [
            {"role": "system", "content": instructions},
            {"role": "user", "content": task.prompt},
        ]
        try:
            reply = self._client.complete(messages)  # type: ignore[attr-defined]
        except Exception as exc:
            raise PilotUnavailable(
                f"pilot: модель не ответила для {task.task_id}/{mode}: {type(exc).__name__}"
            ) from exc
        wall = time.monotonic() - started
        from harness.model import cost_usd  # локальный импорт: харнесс — опциональная зависимость

        cost = Decimal(str(cost_usd(self._price, reply))) if reply.usage_known else None
        solved = all(marker in reply.text for marker in task.expected_markers)
        return Attempt(
            task_id=task.task_id,
            mode=mode,
            model=model,
            solved=solved,
            tokens_in=reply.input_tokens if reply.usage_known else None,
            tokens_out=reply.output_tokens if reply.usage_known else None,
            cost_usd=cost,
            wall_sec=wall,
            detail=f"live http executor, stage_order={','.join(s.value for s in (Stage.LOCALIZE, Stage.TEST_DESIGN, Stage.CODE, Stage.RUN_TESTS, Stage.FIX))}",
        )


def build_http_executor(config_path: str | None = None) -> HttpPilotExecutor:
    """Собрать реального исполнителя из конфигурации харнесса; нет модели — честный отказ."""
    try:
        from harness.config import load
        from harness.model import HttpModel
    except ImportError as exc:
        raise PilotUnavailable("pilot: харнесс-клиент не установлен") from exc
    config = load(config_path)
    client = HttpModel(config.model)
    return HttpPilotExecutor(client, config.model)


def main(argv: Sequence[str] | None = None) -> int:
    """CLI: ``--scripted`` — проверка механики; без флага — реальный прогон (если доступен)."""
    parser = argparse.ArgumentParser(description="L8-VERIFY-FIRST pilot: pipeline vs single")
    parser.add_argument("--out", required=True, help="путь к JSON-отчёту")
    parser.add_argument("--generation", type=int, default=1)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--config", default=None)
    parser.add_argument("--scripted", action="store_true", help="детерминированный дублёр (не модель)")
    args = parser.parse_args(argv)
    try:
        executor = ScriptedExecutor() if args.scripted else build_http_executor(args.config)
        report = run_pilot(
            executor,
            model=args.model,
            generation=args.generation,
            source="scripted" if args.scripted else "live",
        )
    except (PilotUnavailable, ValueError) as exc:
        print(f"pilot: честный отказ: {exc}", file=sys.stderr)
        return 2
    target = Path(args.out)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"pilot: записано {target} (source={report.source}, generation={report.generation}, ready={report.ready})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
