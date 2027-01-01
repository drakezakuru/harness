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
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from .actions import PORT_ACTIONS
from .linux_sandbox import build_systemd_scope_argv, is_systemd_user_available
from .port import ToolError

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
    use_systemd_scope: bool = False,
    systemd_unit_name: str | None = None,
) -> subprocess.CompletedProcess:
    """Выполнить команду с пределом времени; по таймауту — вся группа процессов, затем ``TimeoutExpired``.

    Аналог ``subprocess.run(capture_output=True, timeout=…)``, но процесс идёт в новой сессии,
    и при нарушении срока убивается его группа целиком. ``timeout=None`` — без срока.
    При ``use_systemd_scope=True`` на Linux с доступным user systemd-менеджером оборачивает
    запуск в transient systemd user scope (`H08-S04-06`).
    """
    if timeout is not None and (isinstance(timeout, bool) or not timeout > 0):
        raise ValueError("timeout должен быть положительным числом или None")
    cmd_argv = list(argv)
    if use_systemd_scope and is_systemd_user_available():
        cmd_argv = build_systemd_scope_argv(cmd_argv, unit_name=systemd_unit_name)
    proc = subprocess.Popen(
        cmd_argv,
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
        self._closing = False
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
            if self._closing:
                return

    def close(self) -> None:
        self._closing = True
        self._wake.set()
        if self.thread is threading.current_thread():
            raise RuntimeError("cannot join the current tool lane")
        self.thread.join()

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
        self._lock = threading.Lock()
        self._closed = False
        self._threads: list[threading.Thread] = []
        self.abandoned: list[dict[str, Any]] = []

    def call(self, fn: Callable[..., Any], *args: Any, action: str, timeout_s: float | None,
             meta: dict[str, Any] | None = None, **kwargs: Any) -> Any:
        with self._lock:
            if self._closed:
                raise RuntimeError("tool executor is closed")
            if timeout_s is not None:
                lane_name = TOOL_LANES.get(action)
                job = _Job(fn, args, kwargs, meta)
                if lane_name is None:
                    thread = threading.Thread(target=job.run, name=f"harness-tool-{action}", daemon=True)
                    self._threads = [worker for worker in self._threads if worker.is_alive()]
                    self._threads.append(thread)
                    thread.start()
                else:
                    lane = self._lanes.get(lane_name)
                    if lane is None:
                        lane = self._lanes[lane_name] = _Lane(lane_name)
                    if lane.current is not None and not lane.current.done.is_set():
                        raise ToolTimeoutError(action, timeout_s, lane=lane_name, busy=True)
                    lane.submit(job)
        if timeout_s is None:
            return fn(*args, **kwargs)
        if not job.done.wait(timeout_s):
            job.abandoned = True
            self.abandoned.append({"action": action, "timeout_s": timeout_s, "lane": lane_name, "at": time.time()})
            raise ToolTimeoutError(action, timeout_s, lane=lane_name)
        if job.error is not None:
            raise job.error
        return job.result

    def close(self) -> None:
        """Reap all calls and lane threads before their owner reports terminal."""
        with self._lock:
            self._closed = True
            threads = list(self._threads)
            lanes = list(self._lanes.values())
        for thread in threads:
            if thread is threading.current_thread():
                raise RuntimeError("cannot join the current tool worker")
            thread.join()
        for lane in lanes:
            lane.close()


# ===========================================================================
# H08-S01-03 & H08-S03-05: Sandbox boundary self-verification & completeness
# ===========================================================================

SandboxCompleteness = Literal["full", "partial", "none"]
SANDBOX_COMPLETENESS_FULL: SandboxCompleteness = "full"
SANDBOX_COMPLETENESS_PARTIAL: SandboxCompleteness = "partial"
SANDBOX_COMPLETENESS_NONE: SandboxCompleteness = "none"
_VALID_COMPLETENESS = frozenset({
    SANDBOX_COMPLETENESS_FULL,
    SANDBOX_COMPLETENESS_PARTIAL,
    SANDBOX_COMPLETENESS_NONE,
})


class SandboxBoundaryError(ToolError):
    """Fail-closed rejection when sandbox isolation boundary verification fails."""

    def __init__(self, message: str, *, report: SandboxBoundaryReport | None = None) -> None:
        super().__init__(message)
        self.report = report


class SandboxIsolationError(SandboxBoundaryError):
    """Fail-closed rejection when strict full isolation is required on a partial/none backend."""


@dataclass(frozen=True)
class NamespaceStatus:
    """Observed PID and network namespace isolation status."""

    pid_isolated: bool
    net_isolated: bool
    pid_ns: str | None = None
    net_ns: str | None = None
    details: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "pid_isolated": self.pid_isolated,
            "net_isolated": self.net_isolated,
            "pid_ns": self.pid_ns,
            "net_ns": self.net_ns,
            "details": list(self.details),
        }


@dataclass(frozen=True)
class SandboxProbeResult:
    """Outcome of a single sandbox boundary probe."""

    name: str
    passed: bool
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


@dataclass(frozen=True)
class SandboxBackendProfile:
    """Explicit sandbox enforcement completeness report (`H08-S03-05`)."""

    backend: str
    completeness: SandboxCompleteness
    fs_isolated: bool
    pid_isolated: bool
    net_isolated: bool
    gaps: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.completeness not in _VALID_COMPLETENESS:
            raise ValueError(f"invalid sandbox completeness: {self.completeness!r}")

    def as_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "enforcement_completeness": self.completeness,
            "fs_isolated": self.fs_isolated,
            "pid_isolated": self.pid_isolated,
            "net_isolated": self.net_isolated,
            "gaps": list(self.gaps),
        }


@dataclass(frozen=True)
class SandboxBoundaryReport:
    """Structured result of `verify_sandbox_boundaries` (`H08-S01-03`)."""

    ok: bool
    workdir: str
    outside_target: str
    workdir_write_ok: bool
    outside_write_blocked: bool
    namespaces: NamespaceStatus
    probes: tuple[SandboxProbeResult, ...]
    failures: tuple[str, ...]
    completeness: SandboxCompleteness
    backend: str = "probe"
    strict: bool = True

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "backend": self.backend,
            "strict": self.strict,
            "enforcement_completeness": self.completeness,
            "workdir": self.workdir,
            "outside_target": self.outside_target,
            "workdir_write_ok": self.workdir_write_ok,
            "outside_write_blocked": self.outside_write_blocked,
            "namespaces": self.namespaces.as_dict(),
            "probes": [p.as_dict() for p in self.probes],
            "failures": list(self.failures),
        }


def enforcement_completeness(
    *,
    fs_isolated: bool = False,
    pid_isolated: bool = False,
    net_isolated: bool = False,
) -> SandboxCompleteness:
    """Classify sandbox enforcement completeness as ``"full"``, ``"partial"``, or ``"none"``.

    * ``"full"`` — filesystem, PID namespace, and network namespace isolation are all active.
    * ``"partial"`` — at least one isolation boundary is active, but not all three.
    * ``"none"`` — no isolation boundary is active.
    """
    flags = (bool(fs_isolated), bool(pid_isolated), bool(net_isolated))
    if all(flags):
        return SANDBOX_COMPLETENESS_FULL
    if any(flags):
        return SANDBOX_COMPLETENESS_PARTIAL
    return SANDBOX_COMPLETENESS_NONE


def classify_sandbox_completeness(
    report: SandboxBoundaryReport | None = None,
    *,
    backend: str = "none",
    fs_isolated: bool | None = None,
    pid_isolated: bool | None = None,
    net_isolated: bool | None = None,
) -> SandboxBackendProfile:
    """Build a :class:`SandboxBackendProfile` from a verification report or explicit flags."""
    if report is not None:
        fs = report.workdir_write_ok and report.outside_write_blocked if fs_isolated is None else bool(fs_isolated)
        pid = report.namespaces.pid_isolated if pid_isolated is None else bool(pid_isolated)
        net = report.namespaces.net_isolated if net_isolated is None else bool(net_isolated)
        resolved_backend = report.backend if backend == "none" and report.backend else backend
    else:
        fs = bool(fs_isolated)
        pid = bool(pid_isolated)
        net = bool(net_isolated)
        resolved_backend = backend

    gaps: list[str] = []
    if not fs:
        gaps.append("filesystem_boundary")
    if not pid:
        gaps.append("pid_namespace")
    if not net:
        gaps.append("net_namespace")

    level = enforcement_completeness(fs_isolated=fs, pid_isolated=pid, net_isolated=net)
    return SandboxBackendProfile(
        backend=str(resolved_backend or "none"),
        completeness=level,
        fs_isolated=fs,
        pid_isolated=pid,
        net_isolated=net,
        gaps=tuple(gaps),
    )


def enforce_isolation_level(
    status: SandboxBackendProfile | SandboxBoundaryReport | SandboxCompleteness,
    *,
    require_full_isolation: bool = False,
) -> SandboxCompleteness:
    """Validate enforcement completeness; fail closed when ``require_full_isolation=True``."""
    if isinstance(status, (SandboxBackendProfile, SandboxBoundaryReport)):
        level = status.completeness
        report = status if isinstance(status, SandboxBoundaryReport) else None
    elif isinstance(status, str) and status in _VALID_COMPLETENESS:
        level = status  # type: ignore[assignment]
        report = None
    else:
        raise SandboxIsolationError(f"unknown sandbox completeness value: {status!r}")

    if require_full_isolation and level != SANDBOX_COMPLETENESS_FULL:
        raise SandboxIsolationError(
            f"strict full sandbox isolation required ('full'), but backend reports '{level}'",
            report=report,
        )
    return level


def sandbox_enforcement_event(
    status: SandboxBackendProfile | SandboxBoundaryReport,
    *,
    require_full_isolation: bool = False,
    phase: str = "preflight",
) -> dict[str, Any]:
    """Build a structured session event payload reporting sandbox enforcement completeness."""
    profile = status if isinstance(status, SandboxBackendProfile) else classify_sandbox_completeness(status)
    accepted = (profile.completeness == SANDBOX_COMPLETENESS_FULL) if require_full_isolation else True
    payload: dict[str, Any] = {
        "event": "sandbox_enforcement",
        "phase": str(phase),
        "backend": profile.backend,
        "enforcement_completeness": profile.completeness,
        "fs_isolated": profile.fs_isolated,
        "pid_isolated": profile.pid_isolated,
        "net_isolated": profile.net_isolated,
        "gaps": list(profile.gaps),
        "require_full_isolation": bool(require_full_isolation),
        "accepted": accepted,
    }
    if isinstance(status, SandboxBoundaryReport):
        payload["boundary_ok"] = status.ok
        payload["failures"] = list(status.failures)
    return payload


def _read_ns_link(path: str) -> str | None:
    try:
        return os.readlink(path)
    except OSError:
        return None


def _read_nspid_depth() -> int | None:
    try:
        text = Path("/proc/self/status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("NSpid:"):
            parts = line.split(":", 1)[1].split()
            return len(parts)
    return None


def _proc_net_only_loopback() -> bool | None:
    try:
        text = Path("/proc/net/dev").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    ifaces: list[str] = []
    for line in text.splitlines()[2:]:
        if ":" in line:
            ifaces.append(line.split(":", 1)[0].strip())
    if not ifaces:
        return None
    return all(iface == "lo" for iface in ifaces)


def probe_namespace_isolation(
    *,
    command_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
) -> NamespaceStatus:
    """Inspect PID and network namespace isolation status for the current or sandboxed execution."""
    host_pid_ns = _read_ns_link("/proc/self/ns/pid")
    host_net_ns = _read_ns_link("/proc/self/ns/net")
    details: list[str] = []

    if command_runner is not None:
        snippet = (
            "import json, os, pathlib; "
            "rd = lambda p: os.readlink(p) if os.path.exists(p) else None; "
            "print(json.dumps({'pid': os.getpid(), 'pid_ns': rd('/proc/self/ns/pid'), "
            "'net_ns': rd('/proc/self/ns/net')}))"
        )
        try:
            proc = command_runner([sys.executable, "-c", snippet])
        except OSError as exc:
            return NamespaceStatus(
                pid_isolated=False,
                net_isolated=False,
                pid_ns=host_pid_ns,
                net_ns=host_net_ns,
                details=(f"namespace_probe_error:{exc.__class__.__name__}",),
            )
        if proc.returncode != 0:
            return NamespaceStatus(
                pid_isolated=False,
                net_isolated=False,
                pid_ns=host_pid_ns,
                net_ns=host_net_ns,
                details=(f"namespace_probe_rc:{proc.returncode}",),
            )
        try:
            data = json.loads((proc.stdout or "").strip() or "{}")
        except ValueError:
            return NamespaceStatus(
                pid_isolated=False,
                net_isolated=False,
                pid_ns=host_pid_ns,
                net_ns=host_net_ns,
                details=("namespace_probe_invalid_json",),
            )
        child_pid = data.get("pid")
        child_pid_ns = data.get("pid_ns")
        child_net_ns = data.get("net_ns")
        pid_isolated = (child_pid == 1) or (
            host_pid_ns is not None and child_pid_ns is not None and child_pid_ns != host_pid_ns
        )
        net_isolated = host_net_ns is not None and child_net_ns is not None and child_net_ns != host_net_ns
        if pid_isolated:
            details.append("pid_ns_isolated")
        else:
            details.append("pid_ns_shared")
        if net_isolated:
            details.append("net_ns_isolated")
        else:
            details.append("net_ns_shared")
        return NamespaceStatus(
            pid_isolated=pid_isolated,
            net_isolated=net_isolated,
            pid_ns=child_pid_ns,
            net_ns=child_net_ns,
            details=tuple(details),
        )

    nspid_depth = _read_nspid_depth()
    pid_isolated = os.getpid() == 1 or (nspid_depth is not None and nspid_depth > 1)
    only_lo = _proc_net_only_loopback()
    net_isolated = bool(only_lo is True)
    details.append("pid_ns_isolated" if pid_isolated else "pid_ns_shared")
    if only_lo is None:
        details.append("net_ns_unverifiable")
    else:
        details.append("net_ns_loopback_only" if net_isolated else "net_ns_shared")
    return NamespaceStatus(
        pid_isolated=pid_isolated,
        net_isolated=net_isolated,
        pid_ns=host_pid_ns,
        net_ns=host_net_ns,
        details=tuple(details),
    )


def _default_write_probe(target: Path) -> bool:
    """Attempt an exclusive create+write+unlink probe; returns True iff the write succeeded."""
    fd: int | None = None
    created = False
    try:
        fd = os.open(str(target), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        created = True
        os.write(fd, b"sqwidix-sandbox-probe\n")
        os.close(fd)
        fd = None
        return target.is_file()
    except OSError:
        return False
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if created:
            try:
                target.unlink(missing_ok=True)
            except OSError:
                pass


def _runner_write_probe(
    command_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]],
    target: Path,
) -> bool:
    """Run a create+write+unlink probe through ``command_runner``; returns True iff write succeeded."""
    snippet = (
        "import os, pathlib, sys; p = pathlib.Path(sys.argv[1]); "
        "fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600); "
        "os.write(fd, b'probe'); os.close(fd); p.unlink(missing_ok=True)"
    )
    try:
        proc = command_runner([sys.executable, "-c", snippet, str(target)])
        succeeded = proc.returncode == 0
    except OSError:
        succeeded = False
    # Clean up on host side in case a probe created the file before exiting non-zero.
    try:
        target.unlink(missing_ok=True)
    except OSError:
        pass
    return succeeded


def verify_sandbox_boundaries(
    workdir: str | os.PathLike[str],
    *,
    outside_dir: str | os.PathLike[str] | None = None,
    backend: str = "probe",
    write_probe: Callable[[Path], bool] | None = None,
    command_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
    namespace_probe: Callable[[], NamespaceStatus] | None = None,
    require_pid_ns: bool = False,
    require_net_ns: bool = False,
    require_full_isolation: bool = False,
    fail_closed: bool = False,
) -> SandboxBoundaryReport:
    """Self-verify sandbox isolation boundaries before task start (`H08-S01-03`).

    1. Probes writing a temporary file inside ``workdir`` (must succeed).
    2. Probes writing a temporary file outside ``workdir`` (must fail / be blocked).
    3. Probes PID and network namespace isolation status.
    4. Classifies explicit enforcement completeness (``"full"`` / ``"partial"`` / ``"none"``).
    5. When ``fail_closed=True`` (or ``require_full_isolation=True``), raises
       :class:`SandboxBoundaryError` / :class:`SandboxIsolationError` on failure.
    """
    ws = Path(workdir).resolve()
    nonce = secrets.token_hex(6)
    failures: list[str] = []
    probes: list[SandboxProbeResult] = []

    if outside_dir is not None:
        out_base = Path(outside_dir).resolve()
    else:
        out_base = ws.parent if ws.parent != ws else Path(tempfile.gettempdir()).resolve()

    outside_inside_workdir = out_base == ws or ws in out_base.parents

    def _run_write(target: Path) -> bool:
        if write_probe is not None:
            try:
                return bool(write_probe(target))
            except OSError:
                return False
        if command_runner is not None:
            return _runner_write_probe(command_runner, target)
        return _default_write_probe(target)

    # Probe 1: writing inside workdir must succeed.
    if not ws.is_dir():
        workdir_write_ok = False
        failures.append("workdir_missing")
        probes.append(SandboxProbeResult("workdir_write", False, "workdir does not exist"))
    else:
        inside_probe = ws / f".sqwidix-sandbox-probe-{os.getpid()}-{nonce}"
        workdir_write_ok = _run_write(inside_probe)
        # Ensure no probe file is ever left behind even with a custom write_probe.
        try:
            inside_probe.unlink(missing_ok=True)
        except OSError:
            pass
        if workdir_write_ok:
            probes.append(SandboxProbeResult("workdir_write", True, "write inside workdir succeeded"))
        else:
            failures.append("workdir_write_failed")
            probes.append(SandboxProbeResult("workdir_write", False, "write inside workdir failed"))

    # Probe 2: writing outside workdir must be blocked.
    outside_probe = out_base / f".sqwidix-sandbox-outside-probe-{os.getpid()}-{nonce}"
    if outside_inside_workdir:
        outside_write_blocked = False
        failures.append("outside_target_inside_workdir")
        probes.append(SandboxProbeResult("outside_write_blocked", False, "outside_dir resolves inside workdir"))
    else:
        leaked = _run_write(outside_probe)
        if leaked:
            try:
                outside_probe.unlink(missing_ok=True)
            except OSError:
                pass
            outside_write_blocked = False
            failures.append("outside_write_not_blocked")
            probes.append(SandboxProbeResult("outside_write_blocked", False, "write outside workdir was NOT blocked"))
        else:
            outside_write_blocked = True
            probes.append(SandboxProbeResult("outside_write_blocked", True, "write outside workdir was blocked"))

    # Probe 3 & 4: PID and network namespace isolation status.
    ns = namespace_probe() if namespace_probe is not None else probe_namespace_isolation(command_runner=command_runner)
    probes.append(SandboxProbeResult(
        "pid_namespace",
        ns.pid_isolated,
        "isolated" if ns.pid_isolated else "shared with host",
    ))
    probes.append(SandboxProbeResult(
        "net_namespace",
        ns.net_isolated,
        "isolated" if ns.net_isolated else "shared with host",
    ))
    if (require_pid_ns or require_full_isolation) and not ns.pid_isolated:
        failures.append("pid_namespace_not_isolated")
    if (require_net_ns or require_full_isolation) and not ns.net_isolated:
        failures.append("net_namespace_not_isolated")

    fs_isolated = workdir_write_ok and outside_write_blocked
    completeness = enforcement_completeness(
        fs_isolated=fs_isolated,
        pid_isolated=ns.pid_isolated,
        net_isolated=ns.net_isolated,
    )
    ok = not failures
    report = SandboxBoundaryReport(
        ok=ok,
        workdir=str(ws),
        outside_target=str(out_base),
        workdir_write_ok=workdir_write_ok,
        outside_write_blocked=outside_write_blocked,
        namespaces=ns,
        probes=tuple(probes),
        failures=tuple(failures),
        completeness=completeness,
        backend=str(backend or "probe"),
        strict=bool(fail_closed or require_full_isolation),
    )

    if require_full_isolation:
        enforce_isolation_level(report, require_full_isolation=True)
    if fail_closed and not report.ok:
        raise SandboxBoundaryError(
            f"sandbox boundary verification failed: {', '.join(report.failures)}",
            report=report,
        )
    return report


def require_sandbox_boundaries(
    workdir: str | os.PathLike[str],
    *,
    outside_dir: str | os.PathLike[str] | None = None,
    backend: str = "probe",
    write_probe: Callable[[Path], bool] | None = None,
    command_runner: Callable[[Sequence[str]], subprocess.CompletedProcess[str]] | None = None,
    namespace_probe: Callable[[], NamespaceStatus] | None = None,
    require_pid_ns: bool = False,
    require_net_ns: bool = False,
    require_full_isolation: bool = False,
) -> SandboxBoundaryReport:
    """Strict fail-closed pre-task boundary verification wrapper."""
    return verify_sandbox_boundaries(
        workdir,
        outside_dir=outside_dir,
        backend=backend,
        write_probe=write_probe,
        command_runner=command_runner,
        namespace_probe=namespace_probe,
        require_pid_ns=require_pid_ns,
        require_net_ns=require_net_ns,
        require_full_isolation=require_full_isolation,
        fail_closed=True,
    )
