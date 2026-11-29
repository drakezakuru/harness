"""In-process исполнитель лёгких задач роя (L8-DENSE, плотный режим).

Лёгкие задачи (разведка, парсинг, проверки, ревью текста) выполняются как asyncio-задачи
внутри процесса воркера: сотнями на узел, без отдельного процесса на каждую. Тяжёлые
задачи остаются процессными (`roy_worker` → `roy launch`). Исполнитель держит не больше
`max_concurrent` одновременных лёгких задач и не больше `model_concurrency` одновременных
обращений к модели; по каждой задаче пишет метрики (задача, время, токены) в JSONL.

Что считается лёгкой задачей и как переводить пакет между рантаймами —
`docs/гайды/ГАЙД-ПЛОТНЫЙ-РЕЖИМ.md`.

Модуль намеренно без ORM и HTTP-зависимостей: адаптер модели и обработчики внедряются.
Без адаптера модельные виды (`recon`, `review`, `model`) завершаются явной ошибкой
`no_model_adapter` и никогда не подменяются запуском процесса.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

log = logging.getLogger("swarmdeck.dense")

RUNTIME_PROCESS = "process"
RUNTIME_IN_PROCESS = "in-process"
RUNTIMES = (RUNTIME_PROCESS, RUNTIME_IN_PROCESS)

# Виды лёгких задач: короткие, без записи файлов и shell, максимум несколько вызовов модели.
LIGHT_KINDS = ("recon", "parse", "check", "review", "model")
DEFAULT_LIGHT_KIND = "model"
DEFAULT_MAX_CONCURRENT = 64
DEFAULT_MODEL_CONCURRENCY = 8
DEFAULT_TASK_TIMEOUT_SEC = 600.0
MAX_TEXT = 64 * 1024


class DenseError(Exception):
    """Ошибка исполнителя; сообщение не содержит секретов."""


@dataclass(frozen=True)
class LightSpec:
    job_id: str
    prompt: str
    kind: str = DEFAULT_LIGHT_KIND
    model: str | None = None
    payload: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ModelReply:
    text: str
    tokens_in: int = 0
    tokens_out: int = 0


@dataclass(frozen=True)
class LightResult:
    text: str
    tokens_in: int = 0
    tokens_out: int = 0
    data: Mapping[str, Any] = field(default_factory=dict)


ModelCall = Callable[[LightSpec], Awaitable[ModelReply]]
Handler = Callable[[LightSpec, ModelCall], Awaitable[LightResult]]


async def _model_handler(spec: LightSpec, call: ModelCall) -> LightResult:
    reply = await call(spec)
    return LightResult(text=reply.text, tokens_in=reply.tokens_in, tokens_out=reply.tokens_out)


async def _parse_handler(spec: LightSpec, call: ModelCall) -> LightResult:
    """Локальный парсинг: нормализация текста и извлечение JSON, если он есть. Без модели."""
    text = spec.prompt.strip()
    data: dict[str, Any] = {"chars": len(text), "lines": len(text.splitlines())}
    try:
        data["json"] = json.loads(text)
    except ValueError:
        pass
    return LightResult(text=text, data=data)


async def _check_handler(spec: LightSpec, call: ModelCall) -> LightResult:
    """Локальные проверки текста: непустой, печатный, в пределах размера. Без модели."""
    text = spec.prompt.strip()
    checks = {
        "non_empty": bool(text),
        "printable": all(ch.isprintable() or ch in "\n\r\t" for ch in text),
        "bounded": len(text) <= MAX_TEXT,
    }
    ok = all(checks.values())
    return LightResult(text="ok" if ok else "failed", data={"checks": checks, "ok": ok})


DEFAULT_HANDLERS: Mapping[str, Handler] = {
    "recon": _model_handler,
    "review": _model_handler,
    "model": _model_handler,
    "parse": _parse_handler,
    "check": _check_handler,
}


@dataclass(frozen=True)
class TaskMetric:
    """Метрика одной лёгкой задачи: задача, время, токены, исход."""

    job_id: str
    kind: str
    model: str | None
    started_at: str
    duration_sec: float
    tokens_in: int
    tokens_out: int
    outcome: str  # done | failed | cancelled
    reason: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "model": self.model,
            "started_at": self.started_at,
            "duration_sec": self.duration_sec,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "outcome": self.outcome,
            "reason": self.reason,
        }


class MetricsLog:
    """Метрики в памяти + JSONL-файл (права 600, как у остальных журналов воркера)."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = None if path is None else Path(path)
        self.records: list[TaskMetric] = []
        self._by_job: dict[str, TaskMetric] = {}

    def record(self, metric: TaskMetric) -> None:
        self.records.append(metric)
        self._by_job[metric.job_id] = metric
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(metric.as_dict(), ensure_ascii=False) + "\n")
        except OSError:
            log.warning("метрика %s не записана в файл", metric.job_id)

    def for_job(self, job_id: str) -> TaskMetric | None:
        return self._by_job.get(job_id)

    def totals(self) -> dict[str, Any]:
        done = sum(1 for item in self.records if item.outcome == "done")
        failed = sum(1 for item in self.records if item.outcome == "failed")
        cancelled = sum(1 for item in self.records if item.outcome == "cancelled")
        return {
            "tasks": len(self.records),
            "done": done,
            "failed": failed,
            "cancelled": cancelled,
            "tokens_in": sum(item.tokens_in for item in self.records),
            "tokens_out": sum(item.tokens_out for item in self.records),
            "duration_sec": round(sum(item.duration_sec for item in self.records), 3),
        }


class InProcessExecutor:
    """Пул лёгких задач с лимитом конкурентности и отдельным лимитом вызовов модели."""

    def __init__(
        self,
        *,
        max_concurrent: int = DEFAULT_MAX_CONCURRENT,
        model_concurrency: int = DEFAULT_MODEL_CONCURRENCY,
        model_call: ModelCall | None = None,
        handlers: Mapping[str, Handler] | None = None,
        metrics_path: Path | None = None,
        task_timeout_sec: float = DEFAULT_TASK_TIMEOUT_SEC,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if type(max_concurrent) is not int or max_concurrent < 1:
            raise DenseError("max_concurrent >= 1")
        if type(model_concurrency) is not int or model_concurrency < 1:
            raise DenseError("model_concurrency >= 1")
        if task_timeout_sec <= 0:
            raise DenseError("task_timeout_sec > 0")
        self.max_concurrent = max_concurrent
        self.model_concurrency = model_concurrency
        self.task_timeout_sec = float(task_timeout_sec)
        self._slots = asyncio.Semaphore(max_concurrent)
        self._model_slots = asyncio.Semaphore(model_concurrency)
        self._model_call = model_call
        self._handlers: dict[str, Handler] = {**DEFAULT_HANDLERS, **(handlers or {})}
        self._clock = clock
        self._tasks: dict[str, asyncio.Task] = {}
        self.metrics = MetricsLog(metrics_path)
        self.running = 0
        self.peak_running = 0
        self.model_running = 0
        self.peak_model_running = 0

    def free_slots(self) -> int:
        return max(0, self.max_concurrent - self.running)

    def submit(self, spec: LightSpec) -> asyncio.Task:
        """Поставить лёгкую задачу. Полный пул/неизвестный вид/дубль — явный отказ."""
        if spec.kind not in self._handlers:
            raise DenseError("unknown_kind")
        if spec.job_id in self._tasks:
            raise DenseError("duplicate_job")
        if self.running >= self.max_concurrent:
            raise DenseError("executor_full")
        task = asyncio.create_task(self._run(spec), name=f"dense-{spec.job_id[:32]}")
        self._tasks[spec.job_id] = task
        return task

    async def _call_model(self, spec: LightSpec) -> ModelReply:
        if self._model_call is None:
            raise DenseError("no_model_adapter")
        async with self._model_slots:
            self.model_running += 1
            self.peak_model_running = max(self.peak_model_running, self.model_running)
            try:
                return await self._model_call(spec)
            finally:
                self.model_running -= 1

    async def _run(self, spec: LightSpec) -> LightResult | None:
        started = self._clock()
        started_iso = datetime.fromtimestamp(started, tz=UTC).isoformat()
        outcome, reason = "failed", "unknown"
        result: LightResult | None = None
        async with self._slots:
            self.running += 1
            self.peak_running = max(self.peak_running, self.running)
            try:
                handler = self._handlers[spec.kind]
                result = await asyncio.wait_for(handler(spec, self._call_model), self.task_timeout_sec)
                outcome, reason = "done", None
            except asyncio.CancelledError:
                outcome, reason = "cancelled", "cancelled"
                raise
            except TimeoutError:
                reason = "light_timeout"
            except DenseError as exc:
                reason = str(exc)
            except Exception as exc:  # noqa: BLE001 — сбой задачи не роняет пул; в журнал только тип
                reason = type(exc).__name__
            finally:
                self.running -= 1
                self._tasks.pop(spec.job_id, None)
                self.metrics.record(
                    TaskMetric(
                        job_id=spec.job_id,
                        kind=spec.kind,
                        model=spec.model,
                        started_at=started_iso,
                        duration_sec=round(max(0.0, self._clock() - started), 3),
                        tokens_in=0 if result is None else result.tokens_in,
                        tokens_out=0 if result is None else result.tokens_out,
                        outcome=outcome,
                        reason=reason,
                    )
                )
        return result

    async def shutdown(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
