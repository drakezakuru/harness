"""Серверный worker-адаптер: очередь backend -> harness runtime -> контракт backend.

Этап C плана 04 / этап 3 плана 05. Worker забирает назначение из очереди (`QueuePort.claim`), исполняет его
через настоящий `harness.server_runtime.run_server_task` (задача) или `harness.check_presets.run_preset`
(пресет проверки), продлевает lease heartbeat'ом, наблюдает запрос отмены и возвращает результат/отчёт
через контракт очереди (`complete` / `cancel_ack`). Прод-очередь здесь не трогается: `QueuePort` — протокол,
который на сервере реализуется поверх C01/leases/services backend, а в тестах — фейковой очередью.

Правила контракта (docs/КОНТРАКТ-API-WORKER.md):
- назначение несёт доверенные owner/server/task/run/session/lease, attempt/epoch и expiry; проверяется до
  любых файловых эффектов. Дубль того же назначения возвращает прежнюю квитанцию без нового запуска;
  то же run с другим телом — conflict; истёкшее назначение не исполняется;
- heartbeat продлевает lease; отказ heartbeat (отзыв/СТОП/истечение) останавливает исполнение и НЕ даёт
  ни complete, ни cancel ack — потерянный ответ требует reconciliation, а не фиктивного итога;
  любой неизвестный отказ транспорта очереди (сеть/БД/таймаут) трактуется так же: активность lease не
  доказана, поэтому исполнитель останавливается и попытка уходит в сверку, а не в успех или отмену;
- отмена кооперативная: `should_stop` останавливает цикл, ack разрешён только после фактического выхода
  исполнителя; успешный результат после отмены не публикуется;
- аварийные stop-причины (`model_error`, `protocol_errors`, `crash`, `child_crash`) и неожиданный отказ
  runtime дают `failed`, а не `partial`: частичный успех не выдаётся за честный отказ;
- события — только lifecycle (`agent_started`, `report`) из session.jsonl, без тел инструментов и секретов;
- результат задачи — отчёт плюс манифест изменённых/новых файлов и удалений (`compute_result`), считается
  по опубликованной копии; публикация без активного lease не остаётся на диске.

Исполнение идёт в выделенном серверном каталоге `runs_root/<task_id>/attempt-<n>`; локальный cfg.workspace
не используется. Деньги считает серверный `chat`-мост (резерв -> dispatch -> usage), локального учёта USD нет.
"""

from __future__ import annotations

import concurrent.futures
import json
import math
import os
import re
import shutil
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol
from uuid import UUID

from dontdo.guards import harness_operations as guard
from harness.check_presets import CheckResult, run_preset
from harness.server_model import ServerChatReply
from harness.server_runtime import (
    SERVER_ROLES,
    ServerRunReport,
    ServerRuntimeError,
    compute_result,
    copy_tree,
    run_server_task,
    tree_manifest,
)
from harness.workspace_manifest import (
    ManifestEntry,
    ManifestError,
    canonical_bytes,
    digest_of_bytes,
    parse_entries,
)

_DIGEST = re.compile(r"[0-9a-f]{64}")
_LIFECYCLE_FIELDS = ("agent", "parent", "role", "depth", "partial", "stop_reason")
_FAILED_STOPS = frozenset({"model_error", "protocol_errors", "crash", "child_crash"})
_FAILED_STOP_TEXT = {
    "model_error": "модель не ответила",
    "protocol_errors": "ошибки протокола",
    "crash": "падение харнесса",
    "child_crash": "дочерний агент завершился аварийно",
}
_FAILURE_TEXT_MAX = 1024
_POLL_S = 0.01


class WorkerError(ValueError):
    """Fail closed: сообщение — короткий код, без путей и содержимого."""


class LeaseLost(RuntimeError):
    """Очередь отвергла сообщение: lease отозван/истёк, СТОП или неизвестная попытка. Нужна reconciliation."""

    def __init__(self, code: str = "stale_run") -> None:
        self.code = code
        super().__init__(code)


def _uuid(value: str) -> None:
    try:
        if not isinstance(value, str) or str(UUID(value)) != value:
            raise ValueError
    except (ValueError, AttributeError):
        raise WorkerError("invalid identity") from None


@dataclass(frozen=True)
class WorkerAssignment:
    """Доверенное назначение очереди: связка owner/server/task/run/session/lease плюс fencing и вход.

    Это внутреннее значение адаптера, не HTTP DTO и не AgentBootstrap: UUID и эпохи выдаёт backend.
    `input_root`/`input_manifest`/`input_digest` — проверенная ревизия входа (все три вместе либо все пусты).
    """

    owner_id: str
    server_id: str
    task_id: str
    run_id: str
    session_id: str
    lease_id: str
    attempt_no: int
    run_epoch: int
    expires_at: float
    kind: str = "task"
    goal: str = ""
    role: str = "coder"
    preset: str = ""
    deadline_s: int = 120
    input_root: str | None = None
    input_manifest: tuple[ManifestEntry, ...] | None = None
    input_digest: str | None = None

    def __post_init__(self) -> None:
        for value in (self.owner_id, self.server_id, self.task_id, self.run_id, self.session_id, self.lease_id):
            _uuid(value)
        for value in (self.attempt_no, self.run_epoch):
            if type(value) is not int or not 1 <= value <= 9_223_372_036_854_775_807:
                raise WorkerError("invalid attempt or epoch")
        if type(self.expires_at) not in (int, float) or not math.isfinite(self.expires_at):
            raise WorkerError("invalid expiry")
        if self.kind not in ("task", "check"):
            raise WorkerError("unsupported assignment kind")
        if self.kind == "task":
            if not isinstance(self.goal, str) or not self.goal.strip():
                raise WorkerError("empty goal")
            if self.role not in SERVER_ROLES:
                raise WorkerError("role not allowed")
        else:
            guard.check_preset_name(self.preset)
            guard.check_deadline(self.deadline_s)
        bindings = (self.input_root, self.input_manifest, self.input_digest)
        if any(b is not None for b in bindings):
            if not all(b is not None for b in bindings):
                raise WorkerError("incomplete input binding")
            if not isinstance(self.input_root, str) or not os.path.isabs(self.input_root):
                raise WorkerError("input root must be absolute")
            try:
                parse_entries(self.input_manifest)
            except (ManifestError, TypeError):
                raise WorkerError("invalid input manifest") from None
            if not isinstance(self.input_digest, str) or not _DIGEST.fullmatch(self.input_digest):
                raise WorkerError("invalid input digest")

    def signature(self) -> str:
        """Тело назначения без expiry: продление lease heartbeat'ом не меняет идентичность попытки."""
        body = {k: v for k, v in self.__dict__.items() if k != "expires_at"}
        if self.input_manifest is not None:
            body["input_manifest"] = [dict(e.__dict__) for e in self.input_manifest]
        return json.dumps(body, sort_keys=True, ensure_ascii=False)


@dataclass(frozen=True)
class TaskResult:
    """Отчёт задачи для контракта backend: исход, сводка, расход вызовов и опубликованный результат файлов."""

    outcome: str  # completed | partial | failed
    summary: str
    stop_reason: str
    steps: int
    model_calls: int
    unknown_usage_calls: int
    limitations: tuple[str, ...]
    session: str
    files: tuple[ManifestEntry, ...] = ()
    deleted: tuple[str, ...] = ()
    digest: str = ""


class QueuePort(Protocol):
    """Контракт очереди backend. Реализация на сервере — поверх C01/leases; в тестах — фейковая очередь.

    Все методы, кроме `claim`, проверяют полный tuple owner/server/task/run/attempt/epoch/lease и активность;
    отказ — `LeaseLost`. Повтор `complete`/`cancel_ack` одной попытки идемпотентен.
    `expires_at` и ответ `heartbeat` используют ту же шкалу времени, что и `ServerWorker.clock`.
    """

    def claim(self) -> WorkerAssignment | None: ...

    def heartbeat(self, a: WorkerAssignment) -> float: ...

    def cancel_requested(self, a: WorkerAssignment) -> bool: ...

    def publish_events(self, a: WorkerAssignment, records: Sequence[dict]) -> None: ...

    def complete(self, a: WorkerAssignment, result: TaskResult | CheckResult) -> None: ...

    def cancel_ack(self, a: WorkerAssignment) -> None: ...


def _dedicated(path: Path) -> Path:
    if not path.is_absolute() or ".." in path.parts:
        raise WorkerError("dedicated absolute server path required")
    for component in (*reversed(path.parents), path):
        if component.is_symlink():
            raise WorkerError("server symlink boundary")
    return path


def _lifecycle_records(session_file: Path) -> list[dict]:
    """Только lifecycle-строки session.jsonl с белым списком полей; тела инструментов и секреты не уходят."""
    if not session_file.is_file():
        return []
    records = []
    for line in session_file.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("kind") in ("agent_started", "report"):
            records.append({"kind": record["kind"],
                            **{key: record[key] for key in _LIFECYCLE_FIELDS if key in record}})
    return records


def _failure_summary(stop_reason: str, summary: object) -> str:
    """Непустая безопасная причина отказа: сохраняет очищенный summary, иначе даёт текст по stop_reason."""
    text = summary.strip() if isinstance(summary, str) else ""
    if not text:
        return _FAILED_STOP_TEXT.get(stop_reason, "аварийная остановка запуска")
    return text if len(text) <= _FAILURE_TEXT_MAX else text[:_FAILURE_TEXT_MAX]


def _task_result(report: ServerRunReport, files: tuple[ManifestEntry, ...], deleted: tuple[str, ...],
                 digest: str) -> TaskResult:
    summary = report.summary
    if report.stop_reason == "finish" and not report.partial:
        outcome = "completed"
    elif report.stop_reason in _FAILED_STOPS:
        outcome = "failed"
        summary = _failure_summary(report.stop_reason, report.summary)
    else:
        outcome = "partial"
    limitations = tuple(item.strip() for item in (report.limitations or "").split(";") if item.strip())[:20]
    if report.unknown_usage_calls:
        limitations += (f"unknown_usage_calls={report.unknown_usage_calls}",)
    return TaskResult(outcome=outcome, summary=summary, stop_reason=report.stop_reason, steps=report.steps,
                      model_calls=report.model_calls, unknown_usage_calls=report.unknown_usage_calls,
                      limitations=limitations, session=report.session, files=files, deleted=deleted, digest=digest)


class ServerWorker:
    """Один исполнитель очереди: claim -> исполнение -> heartbeat -> результат/отмена через контракт backend."""

    def __init__(
        self, queue: QueuePort, *, owner_id: str, server_id: str, runs_root: Path,
        chat: Callable[[list[dict[str, str]]], ServerChatReply] | None = None,
        heartbeat_every: float = 15.0, max_steps: int | None = None, max_minutes: float | None = None,
        clock: Callable[[], float] = time.monotonic,
        allow_write: bool = False, confirm: Callable[[str, str], bool] | None = None,
    ) -> None:
        _uuid(owner_id)
        _uuid(server_id)
        if type(heartbeat_every) not in (int, float) or not math.isfinite(heartbeat_every) or heartbeat_every <= 0:
            raise WorkerError("invalid heartbeat interval")
        self.queue, self.owner_id, self.server_id = queue, owner_id, server_id
        self.runs_root = _dedicated(Path(os.path.abspath(runs_root)))
        self.chat, self.clock = chat, clock
        self.heartbeat_every, self.max_steps, self.max_minutes = float(heartbeat_every), max_steps, max_minutes
        self.allow_write, self.confirm = bool(allow_write), confirm
        self._receipts: dict[str, dict] = {}

    # ---- квитанции --------------------------------------------------------------------------------------------------

    def receipt(self, run_id: str) -> dict | None:
        prior = self._receipts.get(run_id)
        return None if prior is None else dict(prior["view"])

    def _remember(self, a: WorkerAssignment, state: str, result: TaskResult | CheckResult | None) -> dict:
        view = {"run_id": a.run_id, "task_id": a.task_id, "state": state, "result": result}
        self._receipts[a.run_id] = {"signature": a.signature(), "view": view}
        return dict(view)

    # ---- вход -------------------------------------------------------------------------------------------------------

    def _prepare_input(self, a: WorkerAssignment, work: Path) -> None:
        """Неизменяемый вход ревизии -> изменяемая копия попытки; сверка манифеста и digest до любого запуска."""
        if a.input_root is None:
            work.mkdir(parents=True, exist_ok=True)
            return
        copy_tree(Path(a.input_root), work)
        manifest = parse_entries(a.input_manifest)
        for entry in manifest:
            os.chmod(work / entry.path, entry.mode, follow_symlinks=False)
        if tree_manifest(work) != manifest:
            raise WorkerError("input copy mismatch")
        if digest_of_bytes(canonical_bytes(manifest)) != a.input_digest:
            raise WorkerError("input digest mismatch")

    # ---- исполнение -------------------------------------------------------------------------------------------------

    def run_once(self) -> dict | None:
        """Забрать одно назначение и исполнить его. Пустая очередь — None; дубль попытки — прежняя квитанция."""
        a = self.queue.claim()
        if a is None:
            return None
        if not isinstance(a, WorkerAssignment):
            raise WorkerError("invalid assignment")
        if (a.owner_id, a.server_id) != (self.owner_id, self.server_id):
            raise WorkerError("owner or server mismatch")
        prior = self._receipts.get(a.run_id)
        if prior is not None:
            if prior["signature"] != a.signature():
                raise WorkerError("conflicting assignment")
            return dict(prior["view"])
        if a.expires_at <= self.clock():
            raise WorkerError("expired assignment")
        if a.kind == "task" and self.chat is None:
            raise WorkerError("chat bridge required")
        run_dir = _dedicated(self.runs_root / a.task_id / f"attempt-{a.attempt_no}")
        work, session_dir = run_dir / "work", run_dir / "session"
        try:
            run_dir.mkdir(mode=0o700, parents=True)
        except FileExistsError:
            raise WorkerError("attempt directory already exists") from None
        try:
            self._prepare_input(a, work)
        except (WorkerError, ServerRuntimeError) as exc:
            # Ни модели, ни файлов результата не было: честный провал через контракт, без входа в runtime.
            shutil.rmtree(run_dir, ignore_errors=True)
            result = self._failure_result(a, str(exc))
            try:
                self.queue.complete(a, result)
            except LeaseLost:
                return self._remember(a, "lost", None)
            except Exception:  # noqa: BLE001 — отказ транспорта: активность lease не доказана
                return self._remember(a, "lost", None)
            return self._remember(a, "failed", result)
        # Копирование снимка может занять весь lease. До входа в runtime повторно
        # проверяем fencing и отмену; завершать ещё не запущенную сессию не нужно.
        try:
            cancelled = self.queue.cancel_requested(a)
            if a.expires_at <= self.clock():
                raise LeaseLost("expired")
            if cancelled:
                self.queue.cancel_ack(a)
        except Exception:  # noqa: BLE001 — подтверждения актуальности/отмены нет
            shutil.rmtree(run_dir, ignore_errors=True)
            return self._remember(a, "lost", None)
        if cancelled:
            shutil.rmtree(run_dir, ignore_errors=True)
            return self._remember(a, "cancelled", None)
        stop = threading.Event()
        cancel_seen = lost = False
        runtime_error = ""
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, thread_name_prefix="harness-worker")
        try:
            future = executor.submit(self._execute, a, work, session_dir, stop)
            current = a
            next_beat = self.clock() + self.heartbeat_every
            while not future.done():
                now = self.clock()
                if now >= next_beat:
                    try:
                        expires = self.queue.heartbeat(current)
                    except LeaseLost:
                        lost = True
                        stop.set()
                        break
                    except Exception:  # noqa: BLE001 — неизвестный отказ транспорта: lease не доказан
                        lost = True
                        stop.set()
                        break
                    if type(expires) not in (int, float) or not math.isfinite(expires) or expires <= self.clock():
                        lost = True
                        stop.set()
                        break
                    current = replace(current, expires_at=float(expires))
                    next_beat = now + self.heartbeat_every
                if not cancel_seen:
                    try:
                        requested = self.queue.cancel_requested(current)
                    except LeaseLost:
                        lost = True
                        stop.set()
                        break
                    except Exception:  # noqa: BLE001 — неизвестный отказ транспорта: lease не доказан
                        lost = True
                        stop.set()
                        break
                    if requested:
                        cancel_seen = True
                        stop.set()
                time.sleep(_POLL_S)
            try:
                report = future.result()  # фактический выход исполнителя до любого ack/complete
            except ServerRuntimeError:
                report = None
            except Exception as exc:  # noqa: BLE001 — неожиданный отказ runtime: failed через контракт, а не падение цикла
                report = None
                runtime_error = type(exc).__name__
        finally:
            executor.shutdown(wait=True)
        if not lost:
            records = _lifecycle_records(session_dir / a.session_id / "session.jsonl")
            if records:
                try:
                    self.queue.publish_events(current, records)
                except LeaseLost:
                    lost = True
                except Exception:  # noqa: BLE001 — отказ транспорта: активность lease не доказана
                    lost = True
        if lost:
            # Потерянный lease не доказывает ни успех, ни остановку: итог не публикуется, нужна сверка.
            shutil.rmtree(run_dir / "result", ignore_errors=True)
            return self._remember(a, "lost", None)
        if not cancel_seen:
            # Запрос отмены мог прийти между опросами, пока исполнитель завершался: успешный результат
            # после отмены не публикуется — проверяем ещё раз после фактического выхода.
            try:
                cancel_seen = bool(self.queue.cancel_requested(current))
            except LeaseLost:
                return self._remember(a, "lost", None)
            except Exception:  # noqa: BLE001 — отказ транспорта: активность lease не доказана
                return self._remember(a, "lost", None)
        if cancel_seen:
            try:
                self.queue.cancel_ack(current)
            except LeaseLost:
                return self._remember(a, "lost", None)
            except Exception:  # noqa: BLE001 — ack без доказанной активности lease не отправляем
                return self._remember(a, "lost", None)
            return self._remember(a, "cancelled", None)
        result = self._build_result(a, report, run_dir, work, runtime_error)
        try:
            self.queue.complete(current, result)
        except LeaseLost:
            shutil.rmtree(run_dir / "result", ignore_errors=True)
            return self._remember(a, "lost", None)
        except Exception:  # noqa: BLE001 — итог без активного lease не оставляем на диске, нужна сверка
            shutil.rmtree(run_dir / "result", ignore_errors=True)
            return self._remember(a, "lost", None)
        state = result.outcome if isinstance(result, TaskResult) else result.status
        return self._remember(a, state, result)

    def drain(self) -> list[dict]:
        """Исполнять назначения, пока очередь не пуста."""
        views = []
        while (view := self.run_once()) is not None:
            views.append(view)
        return views

    def _execute(self, a: WorkerAssignment, work: Path, session_dir: Path, stop: threading.Event):
        if a.kind == "check":
            return run_preset(a.preset, work, deadline_s=a.deadline_s, should_stop=stop.is_set, clock=self.clock)
        return run_server_task(
            goal=a.goal, role=a.role, workdir=work, session_dir=session_dir, session_id=a.session_id,
            chat=self.chat, should_stop=stop.is_set, max_steps=self.max_steps, max_minutes=self.max_minutes,
            allow_write=self.allow_write, confirm=self.confirm,
        )

    def _failure_result(self, a: WorkerAssignment, reason: str) -> TaskResult | CheckResult:
        if a.kind == "check":
            return CheckResult(a.preset, "failed", reason.replace(" ", "_"), None)
        return TaskResult(outcome="failed", summary="Запуск harness не завершён.", stop_reason="not_started",
                          steps=0, model_calls=0, unknown_usage_calls=0, limitations=(reason,), session=a.session_id)

    def _build_result(self, a: WorkerAssignment, report, run_dir: Path, work: Path,
                      runtime_error: str = "") -> TaskResult | CheckResult:
        if a.kind == "check":
            if isinstance(report, CheckResult):
                return report
            return CheckResult(a.preset, "failed", f"runtime_error:{runtime_error}" if runtime_error else "runtime_error", None)
        if report is None:
            return self._failure_result(a, f"runtime_error:{runtime_error}" if runtime_error else "runtime error")
        files: tuple[ManifestEntry, ...] = ()
        deleted: tuple[str, ...] = ()
        digest = ""
        if a.input_manifest is not None and report.stop_reason != "stopped":
            try:
                produced = compute_result(a.input_manifest, work, run_dir / "result")
            except ServerRuntimeError as exc:
                return self._failure_result(a, f"result {exc}")
            files, deleted, digest = produced.files, produced.deleted, produced.digest
        return _task_result(report, files, deleted, digest)


__all__ = ["LeaseLost", "QueuePort", "ServerWorker", "TaskResult", "WorkerAssignment", "WorkerError"]
