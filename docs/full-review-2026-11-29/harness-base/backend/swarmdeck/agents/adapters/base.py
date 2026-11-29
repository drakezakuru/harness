"""Запуск одного CLI: минимальное окружение, ограниченный вывод, срок, отмена всей группы процессов.

Здесь нет ни песочницы, ни сети: изоляцию даёт среда запуска (контейнер, → п. B38), а этот слой гарантирует, что после
возврата не осталось ни одного процесса дерева и что окружение CLI не содержит ничего сверх разрешённого.
Команды конкретных CLI не проверялись на реальных программах (проба версий AGENT-06 не выполнялась); argv задаёт конфигурация.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from dontdo.guards.secrets import redact_text
from swarmdeck.agents.adapters.supervisor import SPAWN_FAILED

TAIL_BYTES = 8192
OUTPUT_LIMIT = 256 * 1024 * 1024  # вывод CLI пишется на диск: бесконечный поток не должен его занять
KILL_GRACE = 3.0  # секунд между SIGTERM и SIGKILL
ENV_ALLOWED = frozenset({"PATH", "LANG", "LC_ALL", "TZ"})  # прочее окружение процесса сервера CLI не передаётся


class ExitKind(StrEnum):
    ok = "ok"
    nonzero = "nonzero"
    timeout = "timeout"
    cancelled = "cancelled"
    output_overflow = "output_overflow"
    spawn_failed = "spawn_failed"


@dataclass(frozen=True)
class CliSpec:
    name: str
    argv: tuple[str, ...]  # `{workdir}` и `{goal_file}` подставляются в элементы целиком, оболочка не используется
    timeout_s: float = 1800.0
    required_outputs: tuple[str, ...] = ()  # относительные пути в workdir: exit 0 без них — не успех


@dataclass(frozen=True)
class CliResult:
    name: str
    kind: ExitKind
    code: int | None
    tail: str  # последние байты вывода, ключи вырезаны
    seconds: float
    outputs_missing: tuple[str, ...] = ()
    descendants_gone: bool = True

    @property
    def succeeded(self) -> bool:
        return self.kind is ExitKind.ok and not self.outputs_missing


def build_env(extra: Mapping[str, str], *, base: Mapping[str, str] | None = None, workdir: Path) -> dict[str, str]:
    source = os.environ if base is None else base
    env = {key: value for key, value in source.items() if key in ENV_ALLOWED}
    env["HOME"] = str(workdir)  # свои настройки CLI живут в рабочем каталоге задачи, а не в профиле пользователя сервера
    env.update(extra)  # только то, что дал запускающий код: адрес шлюза и ограниченный токен запуска
    return env


def _argv(spec: CliSpec, workdir: Path, goal_file: Path) -> list[str]:
    command = [part.replace("{workdir}", str(workdir)).replace("{goal_file}", str(goal_file)) for part in spec.argv]
    # CLI идёт под мини-init: потомки, ушедшие в свою сессию, не переживут CLI (одна группа процессов их не видит)
    return [sys.executable, "-m", "swarmdeck.agents.adapters.supervisor", "--", *command]


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


async def _terminate_group(pgid: int) -> bool:
    """SIGTERM всей группе, затем SIGKILL; True — в группе не осталось ни одного процесса."""
    for sig, wait in ((signal.SIGTERM, KILL_GRACE), (signal.SIGKILL, 5.0)):
        with contextlib.suppress(ProcessLookupError):
            os.killpg(pgid, sig)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if not _group_alive(pgid):
                return True
            await asyncio.sleep(0.05)
    return not _group_alive(pgid)


def _tail_of(handle) -> str:
    size = handle.seek(0, os.SEEK_END)
    handle.seek(max(0, size - TAIL_BYTES))
    return redact_text(handle.read().decode("utf-8", errors="replace"))[0]


async def run_cli(
    spec: CliSpec, *, workdir: Path, goal_file: Path, env: Mapping[str, str], cancel: asyncio.Event | None = None
) -> CliResult:
    """Вывод идёт в файл, а не в канал: потомок, переживший процесс, держал бы канал открытым, и ожидание зависло бы."""
    started = time.monotonic()
    with tempfile.TemporaryFile() as sink:
        try:
            proc = await asyncio.create_subprocess_exec(
                *_argv(spec, workdir, goal_file), cwd=workdir, env=dict(env), stdin=asyncio.subprocess.DEVNULL,
                stdout=sink, stderr=asyncio.subprocess.STDOUT, start_new_session=True,
            )
        except OSError:
            return CliResult(spec.name, ExitKind.spawn_failed, None, "", time.monotonic() - started)
        pgid = proc.pid  # start_new_session: процесс — лидер своей группы
        waiter = asyncio.create_task(proc.wait())
        cancel_task = asyncio.create_task(cancel.wait()) if cancel is not None else None
        interrupted: ExitKind | None = None
        deadline = started + spec.timeout_s
        try:
            while True:
                done, _ = await asyncio.wait(
                    {t for t in (waiter, cancel_task) if t is not None}, timeout=min(1.0, max(0.0, deadline - time.monotonic())),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if waiter in done:
                    break
                if cancel_task in done:
                    interrupted = ExitKind.cancelled
                elif time.monotonic() >= deadline:
                    interrupted = ExitKind.timeout
                elif os.fstat(sink.fileno()).st_size > OUTPUT_LIMIT:
                    interrupted = ExitKind.output_overflow
                if interrupted is not None:
                    break
        except asyncio.CancelledError:
            # отмену самой корутины нельзя оставлять без остановки процесса: иначе CLI продолжит писать в каталог
            await asyncio.shield(_terminate_group(pgid))
            waiter.cancel()
            raise
        finally:
            if cancel_task is not None:
                cancel_task.cancel()
        if interrupted is not None:
            gone = await _terminate_group(pgid)
            await asyncio.wait({waiter}, timeout=5.0)
        else:  # процесс вышел сам, но потомки могли остаться: дерево закрывается всегда
            gone = await _terminate_group(pgid) if _group_alive(pgid) else True
        text, code = _tail_of(sink), proc.returncode
    elapsed = time.monotonic() - started
    if interrupted is not None:
        return CliResult(spec.name, interrupted, code, text, elapsed, descendants_gone=gone)
    if code == SPAWN_FAILED:
        return CliResult(spec.name, ExitKind.spawn_failed, None, text, elapsed, descendants_gone=gone)
    kind = ExitKind.ok if code == 0 else ExitKind.nonzero
    missing = tuple(rel for rel in spec.required_outputs if not _present(workdir, rel)) if kind is ExitKind.ok else ()
    return CliResult(spec.name, kind, code, text, elapsed, outputs_missing=missing, descendants_gone=gone)


def _present(workdir: Path, relative: str) -> bool:
    path = (workdir / relative)
    try:
        resolved = path.resolve(strict=True)
        resolved.relative_to(workdir.resolve())  # символическая ссылка наружу не засчитывается
        return resolved.is_file() and resolved.stat().st_size > 0
    except (OSError, ValueError):
        return False


@dataclass
class ChainReport:
    results: list[CliResult] = field(default_factory=list)
    outcome: str = "failed"  # completed | partial | failed | cancelled | waiting_reconcile
    note: str | None = None


async def run_chain(
    specs: Sequence[CliSpec],
    *,
    workdir: Path,
    goal_file: Path,
    env: Mapping[str, str],
    cancel: asyncio.Event | None = None,
    unresolved_effects: Callable[[], Awaitable[bool]] | None = None,
) -> ChainReport:
    """Строго последовательный fallback: следующий CLI стартует, только когда дерево предыдущего полностью завершено
    (одного писателя в рабочем каталоге достаточно), и никогда — при неразрешённом внешнем эффекте первой попытки."""
    report = ChainReport()
    for spec in specs:
        if cancel is not None and cancel.is_set():
            report.outcome = "cancelled"
            return report
        result = await run_cli(spec, workdir=workdir, goal_file=goal_file, env=env, cancel=cancel)
        report.results.append(result)
        if not result.descendants_gone:
            report.outcome, report.note = "failed", "процессы дерева не удалось завершить: следующий CLI не запускается"
            return report
        if result.kind is ExitKind.cancelled:
            report.outcome = "cancelled"
            return report
        if result.succeeded:
            report.outcome = "completed"
            return report
        if result.kind is ExitKind.ok:  # код 0, но обязательного результата нет — это не успех, и повторять нечего
            report.outcome, report.note = "partial", "нет обязательных результатов: " + ", ".join(result.outputs_missing)
            return report
        if unresolved_effects is not None and await unresolved_effects():
            report.outcome, report.note = "waiting_reconcile", "исход внешнего действия неизвестен: сначала сверка"
            return report
    report.outcome = "failed"
    return report

