"""Background local worker controller, FIFO queue, and steer-store wiring (`S133-09`)."""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from ..config import Config
from ..loop import Deps, Report
from ..safety import redact
from ..steer_store import LocalSteerTransport, SteerConflictError, SteerQueueFullError, SteerStore
from ..stop import CancelToken

MIN_QUEUE_LIMIT = 1
MAX_QUEUE_LIMIT = 8
DEFAULT_QUEUE_LIMIT = 8
MAX_TASK_BYTES = 32 * 1024  # 32 KiB
DEFAULT_STOP_TIMEOUT_S = 5.0
_REDACTION_MARKER = "[секрет вырезан]"


def validate_queue_limit(limit: int) -> int:
    value = int(limit)
    if not MIN_QUEUE_LIMIT <= value <= MAX_QUEUE_LIMIT:
        raise ValueError(f"queue_limit должен быть от {MIN_QUEUE_LIMIT} до {MAX_QUEUE_LIMIT}")
    return value


def validate_task_text(text: str) -> str | None:
    """Return `None` if valid, or a short Russian error message."""
    stripped = str(text).strip()
    if not stripped:
        return "ошибка: пустой текст задачи"
    if len(stripped.encode("utf-8")) > MAX_TASK_BYTES:
        return f"task_too_large: текст задачи превышает 32 КиБ ({MAX_TASK_BYTES} байт)"
    return None


def _clean_steer_text(text: str) -> tuple[str | None, str | None]:
    """Redact steer text and reject empty or secret-only payloads."""
    raw = str(text).strip()
    if not raw:
        return None, "ошибка /steer: пустой текст директивы"
    if len(raw.encode("utf-8")) > MAX_TASK_BYTES:
        return None, f"ошибка /steer: текст превышает 32 КиБ ({MAX_TASK_BYTES} байт)"
    redacted = redact(raw).strip()
    without_markers = redacted.replace(_REDACTION_MARKER, "").strip()
    if not redacted or not without_markers:
        return None, "ошибка /steer: пустой текст после фильтрации секретов"
    return redacted, None


@dataclass(frozen=True)
class WorkerTask:
    session_id: str
    task_text: str
    effective_cfg: Config
    turn_deps: Deps
    display_text: str = ""
    submitted_at: float = field(default_factory=time.time)

    @property
    def preview(self) -> str:
        text = self.display_text or self.task_text
        return redact(text).replace("\n", " ").strip()[:80]


@dataclass(frozen=True)
class WorkerStatus:
    state: str
    session_id: str | None
    elapsed_s: float
    queue_len: int
    queue_limit: int
    last_session_id: str | None = None
    last_summary: str | None = None
    last_error: str | None = None


@dataclass(frozen=True)
class WorkerStopResult:
    status: str  # "idle" | "stopped" | "stopping"
    message: str
    cleared: int = 0
    timed_out: bool = False


class WorkerController:
    """Single-worker background task runner with FIFO queue and durable steer store."""

    def __init__(
        self,
        *,
        run_task_fn: Callable[[Config, Deps, str, str], Report],
        out_fn: Callable[[str], None] = print,
        queue_limit: int = DEFAULT_QUEUE_LIMIT,
        stop_timeout: float = DEFAULT_STOP_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
        on_complete: Callable[[WorkerTask, Report], None] | None = None,
        on_error: Callable[[WorkerTask, BaseException], None] | None = None,
        on_state_change: Callable[[str], None] | None = None,
    ) -> None:
        self._run_task_fn = run_task_fn
        self._out_fn = out_fn
        self.queue_limit = validate_queue_limit(queue_limit)
        self.stop_timeout = float(stop_timeout)
        self._clock = clock
        self._on_complete = on_complete
        self._on_error = on_error
        self._on_state_change = on_state_change

        self._lock = threading.RLock()
        self._io_lock = threading.Lock()
        self._state: str = "idle"
        self._queue: deque[WorkerTask] = deque()
        self._thread: threading.Thread | None = None
        self._active_task: WorkerTask | None = None
        self._active_store: SteerStore | None = None
        self._active_cancel: CancelToken | None = None
        self._started_at: float | None = None
        self._stop_requested: bool = False
        self._last_session_id: str | None = None
        self._last_summary: str | None = None
        self._last_error: str | None = None

    def say(self, text: str) -> None:
        """Thread-safe output helper shared between REPL and worker thread."""
        with self._io_lock:
            self._out_fn(text)

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    def status(self) -> WorkerStatus:
        with self._lock:
            elapsed = max(0.0, self._clock() - self._started_at) if self._started_at is not None else 0.0
            sid = self._active_task.session_id if self._active_task is not None else None
            return WorkerStatus(
                state=self._state,
                session_id=sid,
                elapsed_s=elapsed,
                queue_len=len(self._queue),
                queue_limit=self.queue_limit,
                last_session_id=self._last_session_id,
                last_summary=self._last_summary,
                last_error=self._last_error,
            )

    def _prepare_task_locked(self, task: WorkerTask) -> tuple[Config, Deps, SteerStore, CancelToken]:
        cfg_copy = replace(task.effective_cfg)
        session_dir = Path(cfg_copy.session.dir) / task.session_id
        session_dir.mkdir(parents=True, exist_ok=True)
        store = SteerStore(session_dir)
        transport = LocalSteerTransport(store)
        cancel = CancelToken()

        prev_cancel = task.turn_deps.cancel
        prev_should_stop = task.turn_deps.should_stop
        prev_out = task.turn_deps.out

        def combined_should_stop() -> bool:
            if cancel.is_set:
                return True
            if prev_cancel is not None and prev_cancel.is_set:
                return True
            if prev_should_stop is not None:
                return bool(prev_should_stop())
            return False

        def safe_out(msg: str) -> None:
            with self._io_lock:
                prev_out(msg)

        deps_copy = replace(
            task.turn_deps,
            steer=transport,
            cancel=cancel,
            should_stop=combined_should_stop,
            out=safe_out,
        )
        return cfg_copy, deps_copy, store, cancel

    def _start_worker_locked(self, task: WorkerTask) -> None:
        cfg_copy, deps_copy, store, cancel = self._prepare_task_locked(task)
        self._state = "running"
        self._stop_requested = False
        self._active_task = task
        self._active_store = store
        self._active_cancel = cancel
        self._started_at = self._clock()
        self._notify_state_locked("running")
        thread = threading.Thread(
            target=self._worker_loop,
            args=(task, cfg_copy, deps_copy),
            daemon=True,
            name=f"sqwidix-worker-{task.session_id}",
        )
        self._thread = thread
        thread.start()

    def _notify_state_locked(self, new_state: str) -> None:
        cb = self._on_state_change
        if cb is not None:
            cb(new_state)

    def submit(self, task: WorkerTask) -> tuple[bool, str]:
        """Start a task immediately if `idle`, otherwise reject with `worker_busy`."""
        err = validate_task_text(task.task_text)
        if err is not None:
            return False, err
        with self._lock:
            if self._state != "idle" or (self._thread is not None and self._thread.is_alive()):
                return False, "worker_busy: используйте /queue <текст> или /stop-worker"
            self._start_worker_locked(task)
        return True, task.session_id

    def enqueue(self, task: WorkerTask) -> tuple[bool, str]:
        """Enqueue a task in FIFO order; starts immediately if worker is `idle`."""
        err = validate_task_text(task.task_text)
        if err is not None:
            return False, err
        with self._lock:
            if len(self._queue) >= self.queue_limit:
                return False, f"queue_full: очередь заполнена ({self.queue_limit}/{self.queue_limit})"
            if self._state == "idle" and (self._thread is None or not self._thread.is_alive()):
                if self._queue:
                    self._queue.append(task)
                    next_task = self._queue.popleft()
                    self._start_worker_locked(next_task)
                    return True, f"добавлено в очередь и запущено (осталось в очереди: {len(self._queue)})"
                self._start_worker_locked(task)
                return True, f"воркер свободен — задача запущена (сессия {task.session_id})"
            self._queue.append(task)
            pos = len(self._queue)
            return True, f"добавлено в очередь (позиция {pos}/{self.queue_limit})"

    def list_queue(self) -> list[tuple[int, str, str]]:
        with self._lock:
            return [(idx, item.session_id, item.preview) for idx, item in enumerate(self._queue, 1)]

    def clear_queue(self) -> int:
        with self._lock:
            count = len(self._queue)
            self._queue.clear()
            return count

    def steer(self, text: str) -> tuple[bool, str]:
        """Write a redacted steer directive to the active worker session's `SteerStore`."""
        cleaned, err = _clean_steer_text(text)
        if err is not None:
            return False, err
        assert cleaned is not None
        with self._lock:
            store = self._active_store
            state = self._state
            sid = self._active_task.session_id if self._active_task is not None else None
        if store is None or state == "idle" or sid is None:
            return False, "steer_unavailable: воркер не запущен"
        try:
            item = store.submit(f"repl-{uuid.uuid4().hex[:12]}", "steer", cleaned)
        except (SteerQueueFullError, SteerConflictError, OSError) as exc:
            return False, f"ошибка /steer: {redact(str(exc))}"
        return True, f"steer отправлен (сессия {sid}): {item.text}"

    def request_stop(self, *, clear_queue: bool = False, mode: str = "graceful", reason: str = "user") -> int:
        """Signal cooperative stop without waiting for thread join. Returns cleared queue count."""
        with self._lock:
            cleared = len(self._queue) if clear_queue else 0
            if clear_queue:
                self._queue.clear()
            if self._state == "idle" and (self._thread is None or not self._thread.is_alive()):
                return cleared
            self._stop_requested = True
            self._state = "stopping"
            self._notify_state_locked("stopping")
            if self._active_cancel is not None:
                self._active_cancel.request(mode=mode, reason=reason)  # type: ignore[arg-type]
            return cleared

    def stop(self, *, clear_queue: bool = False, timeout: float | None = None) -> WorkerStopResult:
        """Request cooperative stop and wait up to `timeout` seconds for the worker thread."""
        wait_s = self.stop_timeout if timeout is None else max(0.0, float(timeout))
        with self._lock:
            was_idle = self._state == "idle" and (self._thread is None or not self._thread.is_alive())
            cleared = len(self._queue) if clear_queue else 0
            if clear_queue:
                self._queue.clear()
            if was_idle:
                suffix = f" (очередь очищена: {cleared})" if clear_queue and cleared else ""
                return WorkerStopResult(status="idle", message=f"воркер не запущен{suffix}", cleared=cleared)
            self._stop_requested = True
            self._state = "stopping"
            self._notify_state_locked("stopping")
            if self._active_cancel is not None:
                self._active_cancel.request(mode="graceful", reason="user")
            thread = self._thread

        if wait_s > 0 and thread is not None and thread is not threading.current_thread() and thread.ident is not None:
            thread.join(timeout=wait_s)

        with self._lock:
            still_alive = thread is not None and thread.is_alive()
            if still_alive:
                return WorkerStopResult(
                    status="stopping",
                    message="worker_stopping: воркер завершает текущий шаг",
                    cleared=cleared,
                    timed_out=True,
                )
            suffix = f"; очередь очищена ({cleared})" if clear_queue and cleared else ""
            return WorkerStopResult(
                status="stopped",
                message=f"воркер остановлен{suffix}",
                cleared=cleared,
            )

    def _format_report_message(self, report: Report) -> str:
        summary_safe = redact(str(getattr(report, "summary", "") or ""))
        diff = getattr(report, "diff", None)
        diff_note = f"\n[worker] {redact(str(diff['note']))}" if isinstance(diff, Mapping) and diff.get("note") else ""
        pause_reason = getattr(report, "pause_reason", None)
        pause = f"  пауза: {redact(str(pause_reason))}" if pause_reason else ""
        partial = "  [partial]" if getattr(report, "partial", False) else ""
        return (
            f"[worker] итог: {summary_safe}\n"
            f"[worker] сессия: {report.session}  шагов: {report.steps}  "
            f"фаза: {report.phase}{pause}  потрачено: {report.usd:.4f} USD  "
            f"токены: in={report.tokens_in} out={report.tokens_out}"
            f"{partial}{diff_note}"
        )

    def _worker_loop(self, first_task: WorkerTask, cfg_copy: Config, deps_copy: Deps) -> None:
        current_task = first_task
        current_cfg = cfg_copy
        current_deps = deps_copy
        try:
            while True:
                try:
                    report = self._run_task_fn(current_cfg, current_deps, current_task.task_text, current_task.session_id)
                except Exception as exc:  # noqa: BLE001 — worker exception must keep REPL alive without traceback/secrets
                    err_line = redact(f"worker_error: {type(exc).__name__}")
                    with self._lock:
                        self._last_session_id = current_task.session_id
                        self._last_error = err_line
                        self._last_summary = None
                    if self._on_error is not None:
                        try:
                            self._on_error(current_task, exc)
                        except Exception:  # noqa: BLE001
                            pass
                    self.say(f"[worker] {err_line}")
                else:
                    summary_safe = redact(str(getattr(report, "summary", "") or ""))
                    with self._lock:
                        self._last_session_id = getattr(report, "session", current_task.session_id)
                        self._last_summary = summary_safe
                        self._last_error = None
                    if self._on_complete is not None:
                        try:
                            self._on_complete(current_task, report)
                        except Exception:  # noqa: BLE001
                            pass
                    self.say(self._format_report_message(report))

                with self._lock:
                    if self._stop_requested or not self._queue:
                        break
                    current_task = self._queue.popleft()
                    current_cfg, current_deps, store, cancel = self._prepare_task_locked(current_task)
                    self._state = "running"
                    self._active_task = current_task
                    self._active_store = store
                    self._active_cancel = cancel
                    self._started_at = self._clock()
                    self._notify_state_locked("running")
        finally:
            with self._lock:
                self._state = "idle"
                self._active_task = None
                self._active_store = None
                self._active_cancel = None
                self._started_at = None
                self._thread = None
                self._stop_requested = False
                self._notify_state_locked("idle")
