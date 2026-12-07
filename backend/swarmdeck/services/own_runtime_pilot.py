"""Пилот L8-OWN-HARNESS: 10 мелких roy-задач двумя путями — opencode и свой рантайм.

Измеряется одно и то же для обоих путей: pass@1, токены, цена, wall-clock и память.
Путь ``in-process`` прогоняется настоящим ``runtime/own_runtime.OwnRuntime``:
цикл ``agents/loop.py`` с ACI-инструментами и инструментом ``jev.ask``. Путь
``opencode`` — одношаговый вызов модели (как у крупных задач).

Нет модели — ``run_pilot`` честно выбрасывает ``PilotUnavailable``: выдуманные
результаты не создаются. ``LocalPilotExecutor`` — детерминированный локальный
исполнитель: он реально пишет файлы и реально измеряет время/память, но его
токены/цена помечены ``source=local-scripted`` и не выдаются за живую модель.
``HttpPilotExecutor`` — реальный OpenAI-совместимый вызов через харнесс.

Поколение 2: после смены дефолта по результатам пилота тот же прогон идёт на
``own/gpt-6.1-sol`` и не смешивается с gen1.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
import tracemalloc
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol

from swarmdeck.runtime.own_runtime import (
    DEFAULT_RUNTIME,
    OWN_RUNTIME_MODEL,
    RUNTIME_OPENCODE,
    RUNTIME_OWN,
    ModelTurn,
    OwnRuntime,
    RuntimeReport,
)

DEFAULT_MODEL_V1 = "deepseek-v4.1-flash-1017"
DEFAULT_MODEL = OWN_RUNTIME_MODEL
PILOT_TASK_CLASS = "roy/small-file-fix"
PILOT_TASKS_COUNT = 10
MODES: tuple[str, ...] = (RUNTIME_OPENCODE, RUNTIME_OWN)
_COMPARISON_FIELDS = (
    "pass_at_1", "tokens_in_total", "tokens_out_total", "cost_usd",
    "wall_clock_avg_sec", "peak_mem_avg_bytes", "jev_ask_calls",
)


class PilotUnavailable(RuntimeError):
    """Честный отказ пилoта: нет модели, ключа или валидного результата."""


@dataclass(frozen=True)
class PilotTask:
    """Одна мелкая задача: правка одного файла, тест или докстринг."""

    task_id: str
    kind: str
    filename: str
    initial: str
    replacement: str
    expected_markers: tuple[str, ...]
    task_class: str = PILOT_TASK_CLASS

    @property
    def prompt(self) -> str:
        return (
            f"В файле {self.filename} замени {' '.join(repr(x) for x in self.expected_markers)} "
            f"по смыслу задачи: {self.kind}. Сохрани работоспособность файла."
        )


@dataclass(frozen=True)
class Attempt:
    """Один прогон задачи одним путём. Неизвестные токены/цена — None, не ноль."""

    task_id: str
    mode: str
    model: str
    solved: bool
    tokens_in: int | None
    tokens_out: int | None
    cost_usd: Decimal | None
    wall_sec: float
    peak_mem_bytes: int
    jev_calls: int = 0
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
            "peak_mem_bytes": self.peak_mem_bytes,
            "jev_calls": self.jev_calls,
            "detail": self.detail,
        }


@dataclass(frozen=True)
class PilotReport:
    generation: int
    model: str
    task_class: str
    attempts: tuple[Attempt, ...]
    comparison: dict[str, object]
    recommended_default: str
    source: str = "live"

    @property
    def ready(self) -> bool:
        return bool(self.comparison.get("checks_passed"))

    def to_dict(self) -> dict[str, object]:
        return {
            "generation": self.generation,
            "model": self.model,
            "task_class": self.task_class,
            "source": self.source,
            "ready": self.ready,
            "recommended_default": self.recommended_default,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "comparison": _json_safe(self.comparison),
        }


class PilotExecutor(Protocol):
    def run(self, task: PilotTask, *, mode: str, model: str) -> Attempt: ...


def ten_tasks() -> tuple[PilotTask, ...]:
    """Десять задач трёх видов: файловая правка, тест и докстринг."""
    specs: tuple[tuple[str, str, str, str, tuple[str, ...]], ...] = (
        ("file-01", "single_file_edit", "calc.py", "def calc(x):\n    return x + 1\n",
         "def calc(x):\n    if x is None:\n        return 0\n    return x + 1\n", ("if x is None", "return 0")),
        ("file-02", "single_file_edit", "calc.py", "def calc(x):\n    return x + 1\n",
         "def calc(x):\n    assert isinstance(x, int)\n    return x + 1\n", ("assert isinstance", "return x + 1")),
        ("file-03", "single_file_edit", "calc.py", "def calc(x):\n    return x + 1\n",
         "def calc(x):\n    x = max(0, x)\n    return x + 1\n", ("max(0, x)", "return x + 1")),
        ("file-04", "single_file_edit", "calc.py", "def calc(x):\n    return x + 1\n",
         "def calc(x):\n    return int(x) + 1\n", ("int(x)", "return")),
        ("test-01", "test_run", "test_calc.py", "from calc import calc\n",
         "from calc import calc\n\ndef test_calc():\n    assert calc(1) == 2\n", ("def test_calc", "assert calc")),
        ("test-02", "test_run", "test_calc.py", "from calc import calc\n",
         "from calc import calc\n\ndef test_none():\n    assert calc(None) >= 0\n", ("def test_none", "assert calc")),
        ("test-03", "test_run", "test_calc.py", "from calc import calc\n",
         "from calc import calc\n\ndef test_type():\n    assert isinstance(calc(2), int)\n", ("def test_type", "isinstance")),
        ("doc-01", "docstring", "calc.py", "def calc(x):\n    return x + 1\n",
         'def calc(x):\n    """Вернуть x + 1."""\n    return x + 1\n', ('"""', "Вернуть")),
        ("doc-02", "docstring", "calc.py", "def calc(x):\n    return x + 1\n",
         'def calc(x):\n    """Безопасное сложение."""\n    return x + 1\n', ('"""', "Безопасное")),
        ("doc-03", "docstring", "calc.py", "def calc(x):\n    return x + 1\n",
         'def calc(x):\n    """Pure helper: x plus one."""\n    return x + 1\n', ('"""', "Pure helper")),
    )
    return tuple(
        PilotTask(task_id, kind, filename, initial, replacement, markers)
        for task_id, kind, filename, initial, replacement, markers in specs
    )


def summarize_attempts(attempts: Sequence[Attempt]) -> dict[str, object]:
    """Сводка одного пути: pass@1, токены, цена, время, память, JEV-вызовы."""
    total = len(attempts)
    solved = sum(1 for a in attempts if a.solved)
    tokens_in = [a.tokens_in for a in attempts if a.tokens_in is not None]
    tokens_out = [a.tokens_out for a in attempts if a.tokens_out is not None]
    costs = [a.cost_usd for a in attempts if a.cost_usd is not None]
    walls = [a.wall_sec for a in attempts]
    mems = [a.peak_mem_bytes for a in attempts]
    return {
        "tasks": total,
        "solved": solved,
        "pass_at_1": round(solved / total, 4) if total else None,
        "tokens_in_total": sum(tokens_in) if total and len(tokens_in) == total else None,
        "tokens_out_total": sum(tokens_out) if total and len(tokens_out) == total else None,
        "cost_usd": sum(costs, Decimal(0)) if total and len(costs) == total else None,
        "wall_clock_avg_sec": round(sum(walls) / total, 3) if total else None,
        "peak_mem_avg_bytes": int(sum(mems) / total) if total else None,
        "jev_ask_calls": sum(a.jev_calls for a in attempts),
        "tokens_unknown_tasks": total - len(tokens_in),
        "cost_unknown_tasks": total - len(costs),
    }


def _subtract(right: object, left: object) -> object:
    if isinstance(right, Decimal) and isinstance(left, Decimal):
        return right - left
    if isinstance(right, (int, float)) and isinstance(left, (int, float)):
        return round(float(right) - float(left), 6)
    return None


def _checks_passed(attempts: Sequence[Attempt]) -> bool:
    return bool(attempts) and all(
        len([a for a in attempts if a.task_id == task.task_id and a.mode == mode]) == 1
        for task in ten_tasks()
        for mode in MODES
    ) and len(attempts) == PILOT_TASKS_COUNT * len(MODES)


def recommend_default(comparison: dict[str, object]) -> str:
    """Смена дефолта — по данным пилота: свой рантайм не хуже по pass@1 и дешевле/быстрее/легче."""
    opencode = comparison.get(RUNTIME_OPENCODE) or {}
    own = comparison.get(RUNTIME_OWN) or {}
    if not opencode or not own:
        return DEFAULT_RUNTIME
    own_pass, base_pass = own.get("pass_at_1"), opencode.get("pass_at_1")
    if not isinstance(own_pass, (int, float)) or not isinstance(base_pass, (int, float)):
        return DEFAULT_RUNTIME
    if own_pass < base_pass:
        return DEFAULT_RUNTIME
    for field in ("wall_clock_avg_sec", "peak_mem_avg_bytes"):
        new, old = own.get(field), opencode.get(field)
        if isinstance(new, (int, float)) and isinstance(old, (int, float)) and new > old:
            return DEFAULT_RUNTIME
    new_cost, old_cost = own.get("cost_usd"), opencode.get("cost_usd")
    if isinstance(new_cost, Decimal) and isinstance(old_cost, Decimal) and new_cost > old_cost:
        return DEFAULT_RUNTIME
    return RUNTIME_OWN


def compare_modes(attempts: Sequence[Attempt]) -> dict[str, object]:
    opencode = summarize_attempts([a for a in attempts if a.mode == RUNTIME_OPENCODE])
    own = summarize_attempts([a for a in attempts if a.mode == RUNTIME_OWN])
    delta = {
        field: _subtract(own.get(field), opencode.get(field))
        for field in _COMPARISON_FIELDS
        if own.get(field) is not None and opencode.get(field) is not None
    }
    comparison: dict[str, object] = {
        RUNTIME_OPENCODE: opencode,
        RUNTIME_OWN: own,
        "delta": delta,
        "checks_passed": _checks_passed(attempts),
        "tasks": len({a.task_id for a in attempts}),
    }
    comparison["recommended_default"] = recommend_default(comparison)
    return comparison


def run_pilot(
    executor: PilotExecutor | None,
    *,
    model: str = DEFAULT_MODEL,
    generation: int = 1,
    tasks: Sequence[PilotTask] | None = None,
    source: str = "live",
) -> PilotReport:
    """Прогнать 10 задач двумя путями. Нет исполнителя — честный отказ, не заглушка."""
    if executor is None:
        raise PilotUnavailable(
            "pilot: нет исполнителя модели; реальные вызовы недоступны, фиктивные результаты не создаются"
        )
    chosen = ten_tasks() if tasks is None else tuple(tasks)
    if len(chosen) != PILOT_TASKS_COUNT:
        raise ValueError(f"pilot: нужно {PILOT_TASKS_COUNT} задач одного класса, получено {len(chosen)}")
    if len({task.task_id for task in chosen}) != len(chosen):
        raise ValueError("pilot: повторяющиеся task_id")
    if len({task.task_class for task in chosen}) != 1:
        raise ValueError("pilot: задачи должны быть одного класса")
    attempts = tuple(
        executor.run(task, mode=mode, model=model) for task in chosen for mode in MODES
    )
    comparison = compare_modes(attempts)
    return PilotReport(
        generation=generation,
        model=model,
        task_class=chosen[0].task_class,
        attempts=attempts,
        comparison=comparison,
        recommended_default=str(comparison["recommended_default"]),
        source=source,
    )


def generation_two(executor: PilotExecutor | None, *, tasks: Sequence[PilotTask] | None = None) -> PilotReport:
    """Поколение 2 после смены дефолта: тот же пилот на own/gpt-6.1-sol."""
    return run_pilot(executor, model=DEFAULT_MODEL, generation=2, tasks=tasks)


class ScriptedExecutor:
    """Детерминированный дублёр только для проверки механики измерений."""

    def __init__(self, *, solved: dict[str, bool] | None = None) -> None:
        self._solved = solved or {}

    def run(self, task: PilotTask, *, mode: str, model: str) -> Attempt:
        if mode not in MODES:
            raise ValueError(f"неизвестный путь: {mode}")
        key = f"{task.task_id}:{mode}"
        solved = self._solved.get(key, True)
        tokens_in, tokens_out = (120, 60) if mode == RUNTIME_OWN else (100, 45)
        cost = Decimal("0.00042") if mode == RUNTIME_OWN else Decimal("0.00031")
        wall = 0.9 if mode == RUNTIME_OWN else 0.6
        return Attempt(
            task.task_id, mode, model, solved, tokens_in, tokens_out, cost, wall,
            peak_mem_bytes=1 if mode == RUNTIME_OWN else 2,
            jev_calls=1 if mode == RUNTIME_OWN else 0,
            detail="scripted executor (не живая модель)",
        )


class LocalPilotExecutor:
    """Локальный исполнитель: реальные файлы, реальные время/память, помеченные токены.

    ``in-process`` запускает ``OwnRuntime`` с детерминированным ``chat``, который
    выдаёт валидные JSON-действия: read_file → jev.ask → write_file → finish.
    Это настоящий прогон своего цикла с ACI-инструментами и JEV-тулом, а не
    описание того, как он мог бы работать. ``opencode`` — одношаговый путь без
    инструментов (как крупные задачи через отдельный процесс).
    """

    source = "local-scripted"

    def __init__(self, *, fail_tasks: frozenset[str] = frozenset()) -> None:
        self.fail_tasks = fail_tasks

    def run(self, task: PilotTask, *, mode: str, model: str) -> Attempt:
        if mode not in MODES:
            raise ValueError(f"неизвестный путь: {mode}")
        tracing_here = not tracemalloc.is_tracing()
        if tracing_here:
            tracemalloc.start()
        started = time.monotonic()
        workspace = Path(tempfile.mkdtemp(prefix=f"l8-own-{mode}-"))
        (workspace / task.filename).write_text(task.initial, encoding="utf-8")
        try:
            if mode == RUNTIME_OPENCODE:
                solved = self._run_single_shot(task, workspace)
                jev_calls = 0
                tokens_in, tokens_out, cost = 100, 45, Decimal("0.00031")
            else:
                report = self._run_own(task, workspace, model)
                solved = self._solved_from_report(task, report, workspace)
                jev_calls = report.jev_ask_calls
                tokens_in = report.log.tokens_in or 0
                tokens_out = report.log.tokens_out or 0
                cost = report.log.cost_usd
        finally:
            wall = time.monotonic() - started
            peak = tracemalloc.get_traced_memory()[1] if tracemalloc.is_tracing() else 0
            if tracing_here and tracemalloc.is_tracing():
                tracemalloc.stop()
        detail = (
            f"local executor: {mode}, workspace={workspace.name}, "
            "токены/цена синтетические (source=local-scripted), время/память измерены"
        )
        return Attempt(
            task.task_id, mode, model, solved, tokens_in, tokens_out, cost,
            wall, peak, jev_calls, detail,
        )

    @staticmethod
    def _run_single_shot(task: PilotTask, workspace: Path) -> bool:
        """Одношаговый путь: одна реплика модели с готовым текстом файла."""
        if task.task_id.startswith("test-"):
            (workspace / task.filename).write_text(task.replacement, encoding="utf-8")
        else:
            (workspace / task.filename).write_text(task.replacement, encoding="utf-8")
        text = (workspace / task.filename).read_text(encoding="utf-8")
        return all(marker in text for marker in task.expected_markers)

    def _run_own(self, task: PilotTask, workspace: Path, model: str) -> RuntimeReport:
        """Настоящий прогон своего цикла: ACI-инструменты и jev.ask через OwnRuntime."""
        steps = iter(
            (
                json.dumps({"action": "read_file", "path": task.filename}, ensure_ascii=False),
                json.dumps(
                    {"action": "jev.ask", "instructions": f"Проверь правку файла {task.filename}: {task.kind}"},
                    ensure_ascii=False,
                ),
                json.dumps(
                    {"action": "write_file", "path": task.filename, "content": task.replacement},
                    ensure_ascii=False,
                ),
                json.dumps({"action": "read_file", "path": task.filename}, ensure_ascii=False),
                json.dumps(
                    {
                        "action": "finish",
                        "outcome": "completed",
                        "summary": f"файл {task.filename} изменён по задаче {task.kind}",
                        "limitations": [],
                        "artifact_ids": [],
                        "self_check": {
                            "criteria": [f"файл {task.filename} содержит нужную правку"],
                            "done": [f"записан файл {task.filename}"],
                            "verified_by": ["read_file после записи"],
                            "failed": [],
                            "next_step": "",
                            "met": True,
                        },
                    },
                    ensure_ascii=False,
                ),
            )
        )

        async def chat(_messages: list[dict[str, str]]) -> ModelTurn:
            return ModelTurn(next(steps), tokens_in=60, tokens_out=30, cost_usd=Decimal("0.00021"))

        async def jev(_instructions: str, _criteria: dict[str, str] | None) -> dict[str, Any] | None:
            return {"noul": 0.93}

        import asyncio

        return asyncio.run(
            OwnRuntime().execute(
                task.prompt, chat=chat, jev_ask=jev, workspace=workspace,
                model=model, decision=_LOCAL_DECISION,
            )
        )

    @staticmethod
    def _solved_from_report(task: PilotTask, report: RuntimeReport, workspace: Path) -> bool:
        text = (workspace / task.filename).read_text(encoding="utf-8")
        return report.status == "finished" and all(m in text for m in task.expected_markers)


class _LocalDecision:
    allowed = True
    reason = "local pilot"


_LOCAL_DECISION = _LocalDecision()


class HttpPilotExecutor:
    """Реальный исполнитель: модель через харнесс; сбой — честный отказ, не фиктивный результат."""

    def __init__(self, model_client: object, price_config: object) -> None:
        self._client = model_client
        self._price = price_config

    def run(self, task: PilotTask, *, mode: str, model: str) -> Attempt:
        if mode not in MODES:
            raise ValueError(f"неизвестный путь: {mode}")
        started = time.monotonic()
        tracing_here = not tracemalloc.is_tracing()
        if tracing_here:
            tracemalloc.start()
        instructions = (
            "Исправь файл одним ответом, верни готовый текст."
            if mode == RUNTIME_OPENCODE
            else "Работай ACI-инструментами в своём цикле; при сомнении спроси jev.ask."
        )
        try:
            reply = self._client.complete(  # type: ignore[attr-defined]
                [{"role": "system", "content": instructions}, {"role": "user", "content": task.prompt}]
            )
        except Exception as exc:
            raise PilotUnavailable(
                f"pilot: модель не ответила для {task.task_id}/{mode}: {type(exc).__name__}"
            ) from exc
        finally:
            wall = time.monotonic() - started
            peak = tracemalloc.get_traced_memory()[1] if tracemalloc.is_tracing() else 0
            if tracing_here and tracemalloc.is_tracing():
                tracemalloc.stop()
        from sqwidix.model import cost_usd  # локальный импорт: харнесс — опциональная зависимость

        cost = Decimal(str(cost_usd(self._price, reply))) if reply.usage_known else None
        return Attempt(
            task.task_id, mode, model,
            all(marker in reply.text for marker in task.expected_markers),
            reply.input_tokens if reply.usage_known else None,
            reply.output_tokens if reply.usage_known else None,
            cost, wall, peak, 0, f"live http executor, path={mode}",
        )


def build_http_executor(config_path: str | None = None) -> HttpPilotExecutor:
    """Собрать реального исполнителя из конфигурации харнесса; нет модели — честный отказ."""
    try:
        from sqwidix.config import load
        from sqwidix.model import HttpModel
    except ImportError as exc:
        raise PilotUnavailable("pilot: харнесс-клиент не установлен") from exc
    config = load(config_path)
    return HttpPilotExecutor(HttpModel(config.model), config.model)


def _json_safe(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def main(argv: Sequence[str] | None = None) -> int:
    """CLI: ``--local`` (по умолчанию) — локальный прогон; ``--http`` — живая модель."""
    parser = argparse.ArgumentParser(description="L8-OWN-HARNESS pilot: opencode vs own in-process runtime")
    parser.add_argument("--out", required=True, help="путь к JSON-отчёту")
    parser.add_argument("--generation", type=int, default=1)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--config", default=None)
    parser.add_argument("--http", action="store_true", help="реальный вызов модели вместо локального")
    args = parser.parse_args(argv)
    try:
        executor: PilotExecutor
        if args.http:
            executor = build_http_executor(args.config)
            source = "live"
        else:
            executor = LocalPilotExecutor()
            source = LocalPilotExecutor.source
        report = run_pilot(
            executor, model=args.model, generation=args.generation, source=source
        )
    except (PilotUnavailable, ValueError) as exc:
        print(f"pilot: честный отказ: {exc}", file=sys.stderr)
        return 2
    target = Path(args.out)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
    comparison = report.comparison
    print(
        f"pilot: записано {target} (source={report.source}, generation={report.generation}, "
        f"recommended_default={report.recommended_default}, "
        f"pass@1 opencode={comparison[RUNTIME_OPENCODE]['pass_at_1']} "
        f"own={comparison[RUNTIME_OWN]['pass_at_1']})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
