"""Исполнение инструмента с явным пределом времени (S136-05) и убийство группы процессов (S136-06).

* ``run_bounded`` — внешняя команда в новой сессии (``start_new_session=True``); по таймауту
  ``SIGKILL`` получает вся группа (``killpg``), а не только лидер. ``subprocess.run(timeout=…)``
  убивает одного ребёнка и оставляет его потомков сиротами.
* ``ToolExecutor`` — жёсткий предел wall-clock на один вызов инструмента цикла. Поток Python
  убить нельзя: не уложившийся вызов продолжается в фоне, а его поздний результат отбрасывается.
  Инструменты одной «полосы» (``TOOL_LANES``) всегда исполняются на одном закреплённом потоке:
  синхронные драйверы вроде Playwright привязаны к потоку, в котором созданы.

Пределы здесь — только время (A20): никаких лимитов по токенам или байтам.
"""

from __future__ import annotations

import contextvars
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from harness.actions import PORT_ACTIONS
from harness.port import ToolError

_REAP_S = 5.0

# Дети имеют свои бюджеты времени/шагов, а `wait_children` блокирует по своей семантике; `write` —
# локальная атомарная запись, чьи колбэки пишут чекпоинты на потоке цикла. Всё остальное, что
# доходит до порта инструментов (включая будущие действия таблицы `ACTIONS`), ограничено по времени.
UNTIMED_ACTIONS = frozenset({"spawn", "wait_children", "write"})
TIMED_ACTIONS = frozenset(PORT_ACTIONS) - UNTIMED_ACTIONS | {"mcp_call"}
# Инструменты, обязанные работать на одном потоке: драйвер браузера создаётся при первом вызове.
TOOL_LANES: Mapping[str, str] = {
    "browser_open": "browser", "browser_click": "browser", "browser_type": "browser", "browser_screenshot": "browser",
}


def is_timed_tool(action_type: str) -> bool:
    return action_type in TIMED_ACTIONS


class ToolTimeoutError(ToolError):
    """Инструмент не уложился в отведённое время (или его поток занят таким вызовом)."""

    def __init__(self, action: str, timeout_s: float, *, lane: str | None = None, busy: bool = False) -> None:
        self.action, self.timeout_s, self.lane, self.busy = str(action), float(timeout_s), lane, bool(busy)
        if busy:
            text = (f"инструмент {self.action} не запущен: поток «{lane}» занят предыдущим вызовом, "
                    "который не завершился за отведённое время")
        else:
            text = f"инструмент {self.action} не завершился за {self.timeout_s:g} с"
        super().__init__(text)


TOOL_TIMEOUT_PROTOCOL_TEXT = (
    "Инструмент {action} не завершился за {timeout_s:g} с: результата нет, вызов мог закончиться позднее — "
    "его результат не учитывается. Таймаутов инструментов подряд: {streak} (после {limit} цикл остановится). "
    "Не повторяй тот же вызов: сузь его (меньше строк, точнее путь или шаблон) или выбери другой инструмент. "
    "Если инструмент недоступен — заверши finish с partial=true и опиши, что не сделано."
)
TOOL_BUSY_PROTOCOL_TEXT = (
    "Инструмент {action} не запущен: поток «{lane}» ещё занят предыдущим вызовом, который не завершился "
    "за отведённое время. Таймаутов инструментов подряд: {streak} (после {limit} цикл остановится). "
    "Другие инструменты работают; пока тот вызов не закончился, этот драйвер занят — не повторяй "
    "его вызовы. Если без него не обойтись — заверши finish с partial=true и опиши, что не сделано."
)


def kill_process_group(proc: subprocess.Popen) -> bool:
    """``SIGKILL`` всей группе процессов ``proc`` и уборка лидера; True — группа получила сигнал.

    ``proc`` обязан быть запущен с ``start_new_session=True``: тогда идентификатор его группы
    равен ``proc.pid``. Сигнал отправляется до ``wait``/``poll``: пока лидер не убран ядром
    (зомби), его PID занят и группа не может достаться чужому процессу.
    """
    pid = proc.pid
    signalled = False
    if pid > 1 and hasattr(os, "killpg"):
        try:
            os.killpg(pid, signal.SIGKILL)
            signalled = True
        except ProcessLookupError:
            pass  # группы уже нет — нечего убивать
        except PermissionError:
            pass
    if not signalled:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        proc.wait(timeout=_REAP_S)
    except subprocess.TimeoutExpired:
        pass
    return signalled


def run_bounded(
    argv: Sequence[str] | str,
    *,
    timeout: float | None,
    input: str | bytes | None = None,
    cwd: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """Выполнить команду с пределом времени; по таймауту — вся группа процессов, затем ``TimeoutExpired``.

    Аналог ``subprocess.run(capture_output=True, timeout=…)``, но процесс идёт в новой сессии,
    и при нарушении срока убивается его группа целиком. ``timeout=None`` — без срока.
    """
    if timeout is not None and (isinstance(timeout, bool) or not timeout > 0):
        raise ValueError("timeout должен быть положительным числом или None")
    proc = subprocess.Popen(
        list(argv),
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=None if cwd is None else os.fspath(cwd),
        env=None if env is None else dict(env),
        text=text,
        shell=False,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(input=input, timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_process_group(proc)
        # Не читаем остаток: потомок, вышедший из группы (setsid), мог оставить канал открытым.
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
        raise
    except BaseException:
        kill_process_group(proc)  # вызывающего прервали — группа не должна остаться в фоне
        raise
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


class _Job:
    """Один вызов инструмента: контекст копируется в потоке вызывающего, результат ждёт он же."""

    __slots__ = ("abandoned", "args", "context", "done", "error", "fn", "kwargs", "meta", "result")

    def __init__(self, fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any],
                 meta: dict[str, Any] | None = None) -> None:
        self.fn, self.args, self.kwargs = fn, args, kwargs
        self.context = contextvars.copy_context()
        self.meta = dict(meta or {})
        self.done = threading.Event()
        self.abandoned = False
        self.result: Any = None
        self.error: BaseException | None = None

    def run(self) -> None:
        def body() -> None:
            token = _CURRENT_JOB.set(self)
            try:
                self.result = self.fn(*self.args, **self.kwargs)
            except BaseException as exc:  # noqa: BLE001 — исключение передаётся вызывающему потоку как есть
                self.error = exc
            finally:
                _CURRENT_JOB.reset(token)
        try:
            self.context.run(body)
        finally:
            self.done.set()


_CURRENT_JOB: contextvars.ContextVar[_Job | None] = contextvars.ContextVar("harness_tool_job", default=None)


def current_tool_call() -> dict[str, Any] | None:
    """Факт о вызове инструмента, внутри которого мы сейчас находимся; вне вызова — ``None``.

    ``abandoned=True`` значит, что цикл уже не ждёт этот вызов (истёк его предел времени):
    журнал записывает его позднее завершение как позднее, а не как штатный успех.
    """
    job = _CURRENT_JOB.get()
    return None if job is None else {**job.meta, "abandoned": job.abandoned}


class _Lane:
    """Закреплённый поток для инструментов одной полосы; вызовы на нём строго по очереди.

    Очереди нет: пока текущий вызов не закончился, следующий инструмент полосы не принимается
    (это проверяет ``ToolExecutor.call``), так что слот всегда свободен к моменту передачи.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self._slot: _Job | None = None
        self._wake = threading.Event()
        self.current: _Job | None = None
        self.thread = threading.Thread(target=self._loop, name=f"harness-tool-lane-{name}", daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        while True:
            self._wake.wait()
            self._wake.clear()
            job, self._slot = self._slot, None
            if job is not None:
                job.run()

    def submit(self, job: _Job) -> None:
        self.current = job
        self._slot = job
        self._wake.set()


class ToolExecutor:
    """Вызов инструмента под явным пределом времени (S136-05).

    Поток остановить нельзя: не уложившийся вызов остаётся в фоне и попадает в ``abandoned``,
    его результат никогда не возвращается циклу. Полоса (``TOOL_LANES``) занята таким вызовом —
    следующий её инструмент не ставится в очередь, а сразу получает ``busy``-таймаут.
    """

    def __init__(self) -> None:
        self._lanes: dict[str, _Lane] = {}
        self.abandoned: list[dict[str, Any]] = []

    def call(self, fn: Callable[..., Any], *args: Any, action: str, timeout_s: float | None,
             meta: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        if timeout_s is None:
            return fn(*args, **kwargs)
        lane_name = TOOL_LANES.get(action)
        job = _Job(fn, args, kwargs, meta)
        if lane_name is None:
            threading.Thread(target=job.run, name=f"harness-tool-{action}", daemon=True).start()
        else:
            lane = self._lanes.get(lane_name)
            if lane is None:
                lane = self._lanes[lane_name] = _Lane(lane_name)
            if lane.current is not None and not lane.current.done.is_set():
                raise ToolTimeoutError(action, timeout_s, lane=lane_name, busy=True)
            lane.submit(job)
        if not job.done.wait(timeout_s):
            job.abandoned = True
            self.abandoned.append({"action": action, "timeout_s": timeout_s, "lane": lane_name, "at": time.time()})
            raise ToolTimeoutError(action, timeout_s, lane=lane_name)
        if job.error is not None:
            raise job.error
        return job.result
