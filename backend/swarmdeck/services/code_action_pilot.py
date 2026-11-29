"""Пилот L8-CODE-ACTION: три задачи, code-as-action против tool-call цикла.

Каждая задача исполняется по-настоящему во временном каталоге: один Python-блок
через ``runtime/code_action.execute_code`` против последовательности реальных
файловых инструментов. Измеряются шаги, размер действий (оценка токенов chars/4)
и wall-clock; настоящие токены модели остаются ``None`` — в этой среде нет
платного вызова, и выдуманные числа недопустимы. Поколение 2 фиксирует дефолт
``own/gpt-6.1-sol``; фактический перезапуск контроллера — не задача пакета.
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from swarmdeck.agents.repo_map import RepoMapCache
from swarmdeck.runtime.code_action import CodeLimits, execute_code

DEFAULT_MODEL_V1 = "deepseek-v4.1-flash-1017"
DEFAULT_MODEL = "own/gpt-6.1-sol"
PILOT_TASK_CLASSES: tuple[str, ...] = ("edit-function", "new-test", "config")
MODES: tuple[str, ...] = ("code_action", "tool_call")
TOKENS_PER_CHAR = 4


class PilotUnavailable(RuntimeError):
    """Честный отказ: нет исполнителя или результат задачи не подтверждён файлом."""


@dataclass(frozen=True)
class PilotTask:
    task_id: str
    task_class: str
    prompt: str
    expected_file: str
    marker: str
    seed_file: str
    seed_content: str
    code_block: str
    tool_steps: tuple[dict[str, str], ...]


@dataclass(frozen=True)
class Attempt:
    task_id: str
    task_class: str
    mode: str
    model: str
    generation: int
    steps: int
    action_chars: int
    tokens_est: int
    tokens_in: int | None
    tokens_out: int | None
    wall_sec: float
    solved: bool
    source: str
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "task_class": self.task_class,
            "mode": self.mode,
            "model": self.model,
            "generation": self.generation,
            "steps": self.steps,
            "action_chars": self.action_chars,
            "tokens_est": self.tokens_est,
            "tokens_est_source": f"chars/{TOKENS_PER_CHAR}",
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "wall_sec": round(self.wall_sec, 4),
            "solved": self.solved,
            "source": self.source,
            "detail": self.detail,
        }


class PilotExecutor(Protocol):
    def run(self, task: PilotTask, *, mode: str, model: str, generation: int) -> Attempt: ...


@dataclass(frozen=True)
class PilotReport:
    generation: int
    model: str
    attempts: tuple[Attempt, ...]
    comparison: dict[str, Any]
    source: str = "local-scripted"

    @property
    def ready(self) -> bool:
        return bool(self.comparison.get("checks_passed"))

    def to_dict(self) -> dict[str, object]:
        return {
            "generation": self.generation,
            "model": self.model,
            "source": self.source,
            "ready": self.ready,
            "attempts": [attempt.to_dict() for attempt in self.attempts],
            "comparison": self.comparison,
        }


def three_tasks() -> tuple[PilotTask, ...]:
    edit_code = '''\
from pathlib import Path
path = Path("target.py")
before = path.read_text(encoding="utf-8")
assert "return x + 1" in before
path.write_text(before.replace("return x + 1", "return x + 2"), encoding="utf-8")
assert "return x + 2" in path.read_text(encoding="utf-8")
print("edit-function: ok")
'''
    test_code = '''\
from pathlib import Path
path = Path("test_target.py")
path.write_text("def test_compute():\\n    assert compute(1) == 3\\n", encoding="utf-8")
assert "assert compute(1) == 3" in path.read_text(encoding="utf-8")
print("new-test: ok")
'''
    config_code = '''\
import json
from pathlib import Path
path = Path("config.json")
data = json.loads(path.read_text(encoding="utf-8"))
data["limit"] = 2
data["mode"] = "code"
path.write_text(json.dumps(data, ensure_ascii=False) + "\\n", encoding="utf-8")
assert "\\"mode\\": \\"code\\"" in path.read_text(encoding="utf-8")
print("config: ok")
'''
    return (
        PilotTask(
            "L8CA-E1", "edit-function", "Изменить функцию compute: результат x + 2",
            "target.py", "return x + 2", "target.py", "def compute(x):\n    return x + 1\n",
            edit_code,
            (
                {"action": "repo_map", "query": "compute"},
                {"action": "read_file", "path": "target.py"},
                {"action": "edit_file", "path": "target.py", "old": "return x + 1", "new": "return x + 2"},
                {"action": "read_file", "path": "target.py"},
            ),
        ),
        PilotTask(
            "L8CA-T1", "new-test", "Добавить тест на compute(1) == 3",
            "test_target.py", "assert compute(1) == 3", "target.py", "def compute(x):\n    return x + 2\n",
            test_code,
            (
                {"action": "repo_map", "query": "compute"},
                {"action": "read_file", "path": "target.py"},
                {"action": "write_file", "path": "test_target.py", "content": "def test_compute(): assert compute(1) == 3"},
                {"action": "read_file", "path": "test_target.py"},
            ),
        ),
        PilotTask(
            "L8CA-C1", "config", "В config.json выставить limit=2 и mode=code",
            "config.json", '"mode": "code"', "config.json", '{"limit": 1}\n',
            config_code,
            (
                {"action": "list_dir", "path": "."},
                {"action": "read_file", "path": "config.json"},
                {"action": "edit_file", "path": "config.json", "old": '"limit": 1', "new": '"limit": 2, "mode": "code"'},
                {"action": "read_file", "path": "config.json"},
            ),
        ),
    )


class LocalExecutor:
    """Исполнитель без модели: реальные файловые действия, scripted-ответ агента."""

    def run(self, task: PilotTask, *, mode: str, model: str, generation: int) -> Attempt:
        import tempfile

        if mode not in MODES:
            raise PilotUnavailable(f"неизвестный режим: {mode}")
        with tempfile.TemporaryDirectory(prefix="l8-code-action-") as tmp:
            root = Path(tmp)
            (root / task.seed_file).write_text(task.seed_content, encoding="utf-8")
            started = time.perf_counter()
            if mode == "code_action":
                result = execute_code(task.code_block, root=root, limits=CodeLimits(timeout_sec=20.0))
                if result.exit_code != 0:
                    raise PilotUnavailable(f"{task.task_id}: блок завершился {result.exit_code}: {result.stderr[-300:]}")
                steps, chars = 1, len(task.code_block)
                detail = result.stdout.strip()
            else:
                cache = RepoMapCache()
                steps, chars = 0, 0
                for action in task.tool_steps:
                    steps += 1
                    chars += len(json.dumps(action, ensure_ascii=False))
                    kind = action["action"]
                    if kind == "repo_map":
                        cache.get(root).render(query=action.get("query", ""))
                    elif kind == "list_dir":
                        sorted(p.name for p in root.iterdir())
                    elif kind == "read_file":
                        (root / action["path"]).read_text(encoding="utf-8")
                    elif kind in ("edit_file", "write_file"):
                        target = root / action["path"]
                        if kind == "write_file":
                            target.write_text(action["content"], encoding="utf-8")
                        else:
                            text = target.read_text(encoding="utf-8")
                            if action["old"] not in text:
                                raise PilotUnavailable(f"{task.task_id}: edit_file не нашёл фрагмент")
                            target.write_text(text.replace(action["old"], action["new"], 1), encoding="utf-8")
                    else:
                        raise PilotUnavailable(f"{task.task_id}: неизвестный инструмент {kind}")
                detail = f"{steps} файловых действий"
            wall = time.perf_counter() - started
            solved = task.marker in (root / task.expected_file).read_text(encoding="utf-8")
            return Attempt(
                task.task_id, task.task_class, mode, model, generation, steps, chars,
                math.ceil(chars / TOKENS_PER_CHAR), None, None, wall, solved, "local-scripted", detail,
            )


def _mean(values: Sequence[float]) -> float:
    return round(sum(values) / len(values), 4) if values else 0.0


def compare_modes(attempts: Sequence[Attempt]) -> dict[str, Any]:
    """Сравнение по шагам, оценке токенов и времени; реальные токены — None."""
    by_mode = {
        mode: [attempt for attempt in attempts if attempt.mode == mode] for mode in MODES
    }
    if any(not group for group in by_mode.values()):
        raise PilotUnavailable("сравнение невозможно: нет попыток в одном из режимов")
    summaries = {
        mode: {
            "tasks": len(group),
            "solved": sum(attempt.solved for attempt in group),
            "steps_avg": _mean([float(a.steps) for a in group]),
            "tokens_est_avg": _mean([float(a.tokens_est) for a in group]),
            "wall_sec_avg": _mean([a.wall_sec for a in group]),
            "tokens_real_avg": None,
        }
        for mode, group in by_mode.items()
    }
    left, right = summaries["code_action"], summaries["tool_call"]
    comparison = {
        "modes": summaries,
        "delta_code_action_minus_tool_call": {
            key: round(left[key] - right[key], 4)
            for key in ("steps_avg", "tokens_est_avg", "wall_sec_avg")
        },
        "tokens_real_note": "нет платного вызова модели: tokens_in/tokens_out = null, не ноль",
        "checks_passed": all(all(attempt.solved for attempt in group) for group in by_mode.values()),
    }
    return comparison


def run_pilot(
    executor: PilotExecutor | None,
    *,
    tasks: Sequence[PilotTask] | None = None,
    generation: int = 1,
    model: str | None = None,
) -> PilotReport:
    if executor is None:
        executor = LocalExecutor()
    chosen = tuple(tasks) if tasks is not None else three_tasks()
    if len(chosen) != 3:
        raise PilotUnavailable("пилот должен содержать ровно три задачи")
    attempts = tuple(
        executor.run(task, mode=mode, model=model or DEFAULT_MODEL, generation=generation)
        for task in chosen for mode in MODES
    )
    comparison = compare_modes(attempts)
    return PilotReport(generation, model or DEFAULT_MODEL, attempts, comparison)


def generation_two(executor: PilotExecutor | None = None, *, tasks: Sequence[PilotTask] | None = None) -> PilotReport:
    """Тот же пилот на дефолте поколения 2; смену дефолта контроллера пакет не выполняет."""
    return run_pilot(executor, tasks=tasks, generation=2, model=DEFAULT_MODEL)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Пилот L8-CODE-ACTION: 3 задачи × 2 режима")
    parser.add_argument("--out", default="", help="путь JSON-отчёта")
    parser.add_argument("--generation", type=int, choices=(1, 2), default=1)
    args = parser.parse_args(argv)
    try:
        report = run_pilot(None, generation=args.generation, model=DEFAULT_MODEL if args.generation == 2 else DEFAULT_MODEL_V1)
    except PilotUnavailable as exc:
        print(f"pilot: честный отказ: {exc}", file=sys.stderr)
        return 2
    payload = report.to_dict()
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    print(f"pilot: generation={report.generation} model={report.model} ready={report.ready} "
          f"attempts={len(report.attempts)} source={report.source}")
    return 0 if report.ready else 1


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = [
    "DEFAULT_MODEL", "DEFAULT_MODEL_V1", "MODES", "PILOT_TASK_CLASSES", "TOKENS_PER_CHAR",
    "Attempt", "LocalExecutor", "PilotExecutor", "PilotReport", "PilotTask", "PilotUnavailable",
    "compare_modes", "generation_two", "main", "run_pilot", "three_tasks",
]
