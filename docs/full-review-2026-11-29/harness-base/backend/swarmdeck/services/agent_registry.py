"""agent-registry: реестр всех агентов независимо от способа запуска (архитектура РОЛИ-2026-10-17).

Любой запуск — bash-рой (`roy launch`), бэкенд-задача, планировщик, event-bus — обязан
регистрироваться: id, имя, роль/задача, способ запуска, путь к логу, pid. Панель «Рой» читает
список и живой лог (tail файла), владелец может остановить агента (сигнал процессу / отмена
задачи) или внести правку (steer).

Стоп — честный (B16): «stopped» ставится только когда процесса уже нет; после сигнала —
«stopping», финальный статус приносит хук выхода лаунчера или синк задачи. Чужой pid (повторно
занятый другим процессом) не трогаем: совпадение проверяется по `/proc/<pid>/cwd`.
Legacy steer ставит указание только в `task_overrides`; stdout лог не канал доставки.
Новый receipted/run-bound путь — `registry_directives`, только для поддержанного loop consumer.
"""

from __future__ import annotations

import asyncio
import os
import signal
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import case, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.agent_registry import AgentRegistryEntry
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.roy_control import RoyNode
from swarmdeck.services import steering
from swarmdeck.services.common import database_errors, db_now, uuid_of
from swarmdeck.wire.enums import TERMINAL_TASK_STATES
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import format_time, int_to_rev

LAUNCH_METHODS = ("roy-bash", "backend", "scheduler", "event-bus")
TERMINAL_STATUSES = ("stopped", "done", "failed")
ACTIVE_STATUSES = ("queued", "running", "stopping")
_ALIVE_AFTER_SECONDS = 120  # пульс старше этого — агент считается молчащим (alive=false)

MAX_NAME = 120
MAX_ROLE = 64
MAX_NODE = 64
MAX_GOAL = 2000
MAX_STEER = steering.MAX_TEXT
MAX_TAIL_BYTES = 64 * 1024
MAX_TAIL_LINES = 500
DEFAULT_LOG_ROOTS = ("/srv/work/", "/srv/work-roy/")  # логи агентов живут только в рабочих копиях роя

_STEER_PREFIX = "[УКАЗАНИЕ ВЛАДЕЛЬЦА ИЗ ПАНЕЛИ]"
_TASK_STATE_TO_STATUS = {"done": "done", "failed": "failed", "cancelled": "stopped"}


def _text(value: Any, *, limit: int, field: str, multiline: bool = False) -> str:
    if not isinstance(value, str):
        raise SwarmError(ErrorCode.validation_error)
    value = value.strip()
    alphabet = value if multiline else value.replace("\n", " ").replace("\r", " ")
    if not value or len(value) > limit or not all(ch.isprintable() for ch in alphabet):
        raise SwarmError(ErrorCode.validation_error)
    return value if multiline else alphabet.strip()


def _node(value: Any) -> str | None:
    """Идентификатор узла — одно слово без пробелов (chi1, lon1): он уходит в фильтры и панель."""
    if value is None or value == "":
        return None
    node = _text(value, limit=MAX_NODE, field="node_id")
    if any(ch.isspace() for ch in node):
        raise SwarmError(ErrorCode.validation_error)
    return node


async def _resolve_node(session: AsyncSession, value: Any) -> uuid.UUID | None:
    """Нормализуем узел к uuid `roy_nodes.node_id`: принимаем и uuid, и имя узла (`chi1`).

    В реестре агентов хранится только uuid — join'ы карты и статистики идут по типу,
    без `node_id::text`. Неизвестный узел — ошибка валидации (FK не должен падать в БД).
    """
    node = _node(value)
    if node is None:
        return None
    try:
        candidate = uuid.UUID(node)
    except ValueError:
        candidate = None
    found = await session.scalar(
        select(RoyNode.node_id).where(
            RoyNode.node_id == candidate if candidate is not None else RoyNode.name == node
        )
    )
    if found is None:
        raise SwarmError(ErrorCode.validation_error)
    return uuid_of(found)


def _pid(value: Any) -> int | None:
    if value is None:
        return None
    # pid 0/1 и отрицательные не принимаем: сигнал им — сигнал чужой системе
    if type(value) is not int or not 2 <= value <= 4_194_304:
        raise SwarmError(ErrorCode.validation_error)
    return value


def _log_path(value: Any, *, roots: tuple[str, ...]) -> str | None:
    """Абсолютный путь внутри разрешённых корней; `..` и уход по симлинку-имени не принимаются."""
    if value is None:
        return None
    if not isinstance(value, str) or "\x00" in value:
        raise SwarmError(ErrorCode.validation_error)
    normalized = os.path.normpath(value)
    if not normalized.startswith("/"):
        raise SwarmError(ErrorCode.validation_error)
    if not any(normalized == root.rstrip("/") or normalized.startswith(root) for root in roots):
        raise SwarmError(ErrorCode.validation_error)
    return normalized


def _view(entry: AgentRegistryEntry, *, now: datetime) -> dict[str, Any]:
    age = None if entry.heartbeat_at is None else max(0, int((now - entry.heartbeat_at).total_seconds()))
    alive = entry.status in ACTIVE_STATUSES and age is not None and age <= _ALIVE_AFTER_SECONDS
    return {
        "agent_id": str(entry.agent_id),
        "name": entry.name,
        "role": entry.role,
        "goal": entry.goal,
        "launch_method": entry.launch_method,
        "status": entry.status,
        "task_id": None if entry.task_id is None else str(entry.task_id),
        "node_id": None if entry.node_id is None else str(entry.node_id),
        "log_path": entry.log_path,
        "pid": entry.pid,
        "alive": alive,
        "heartbeat_age_seconds": age,
        "registered_at": format_time(entry.registered_at),
        "updated_at": format_time(entry.updated_at),
        "finished_at": None if entry.finished_at is None else format_time(entry.finished_at),
        "last_steer_at": None if entry.last_steer_at is None else format_time(entry.last_steer_at),
        "revision": int_to_rev(entry.revision),
    }


async def _entry(session: AsyncSession, agent_id: uuid.UUID | str, *, lock: bool = False) -> AgentRegistryEntry:
    stmt = (select(AgentRegistryEntry).where(AgentRegistryEntry.agent_id == uuid_of(agent_id))
            .execution_options(populate_existing=True))
    if lock:
        stmt = stmt.with_for_update()
    entry = await session.scalar(stmt)
    if entry is None:
        raise SwarmError(ErrorCode.not_found)
    return entry


@database_errors
async def register(
    session: AsyncSession,
    *,
    name: Any,
    role: Any,
    goal: Any = "",
    launch_method: Any,
    task_id: uuid.UUID | str | None = None,
    node_id: Any = None,
    log_path: Any = None,
    pid: Any = None,
    log_roots: tuple[str, ...] = DEFAULT_LOG_ROOTS,
) -> dict[str, Any]:
    """Новая строка реестра на каждый запуск; повторный запуск того же имени — отдельная строка."""
    if launch_method not in LAUNCH_METHODS:
        raise SwarmError(ErrorCode.validation_error)
    if not isinstance(goal, str) or len(goal) > MAX_GOAL:
        raise SwarmError(ErrorCode.validation_error)
    task_uuid = None if task_id is None else uuid_of(task_id)
    node = await _resolve_node(session, node_id)
    now = await db_now(session)
    entry = AgentRegistryEntry(
        agent_id=uuid.uuid4(),
        name=_text(name, limit=MAX_NAME, field="name"),
        role=_text(role, limit=MAX_ROLE, field="role"),
        goal=goal.strip(),
        launch_method=launch_method,
        status="running" if pid is not None else "queued",
        task_id=task_uuid,
        node_id=node,
        log_path=_log_path(log_path, roots=log_roots),
        pid=_pid(pid),
        heartbeat_at=now,
        registered_at=now,
        updated_at=now,
    )
    session.add(entry)
    await session.flush()
    return _view(entry, now=now)


@database_errors
async def heartbeat(session: AsyncSession, agent_id: uuid.UUID | str, *, status: Any = None) -> dict[str, Any]:
    """Пульс агента; `status` done/failed/stopped — финальное состояние от самого агента/лаунчера."""
    entry = await _entry(session, agent_id, lock=True)
    if entry.status in TERMINAL_STATUSES:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(entry.revision))
    if status is not None:
        if status not in ("running", *TERMINAL_STATUSES):
            raise SwarmError(ErrorCode.validation_error)
        entry.status = status
    now = await db_now(session)
    entry.heartbeat_at = now
    entry.updated_at = now
    if entry.status in TERMINAL_STATUSES and entry.finished_at is None:
        entry.finished_at = now
    entry.revision += 1
    await session.flush()
    return _view(entry, now=now)


@database_errors
async def list_agents(session: AsyncSession, *, limit: int = 200) -> list[dict[str, Any]]:
    """Сначала активные (по свежести регистрации), за ними завершённые; лимит — защита от разрастания."""
    if type(limit) is not int or not 1 <= limit <= 500:
        raise SwarmError(ErrorCode.validation_error)
    stmt = (
        select(AgentRegistryEntry)
        .order_by(
            case((AgentRegistryEntry.status.in_(TERMINAL_STATUSES), 1), else_=0),
            desc(AgentRegistryEntry.registered_at),
        )
        .limit(limit)
    )
    now = await db_now(session)
    return [_view(row, now=now) for row in (await session.scalars(stmt)).all()]


@database_errors
async def get_entry(session: AsyncSession, agent_id: uuid.UUID | str) -> dict[str, Any]:
    """Одна запись реестра по id — служебная поверхность лаунчера (без неё не понять финал)."""
    entry = await _entry(session, agent_id)
    return _view(entry, now=await db_now(session))


@database_errors
async def latest_by_name(session: AsyncSession, name: Any) -> dict[str, Any] | None:
    """Свежий непустой запуск по имени: активный важнее завершённого, иначе — последний завершённый.

    Нужен лаунчеру (`roy stop <имя>`), который не знает agent_id, но знает имя папки агента.
    """
    normalized = _text(name, limit=MAX_NAME, field="name")
    stmt = (
        select(AgentRegistryEntry)
        .where(AgentRegistryEntry.name == normalized)
        .order_by(
            case((AgentRegistryEntry.status.in_(TERMINAL_STATUSES), 1), else_=0),
            desc(AgentRegistryEntry.registered_at),
        )
        .limit(1)
    )
    entry = await session.scalar(stmt)
    if entry is None:
        return None
    return _view(entry, now=await db_now(session))


def read_tail(path: str | Path, *, max_lines: int = 200, max_bytes: int = MAX_TAIL_BYTES) -> dict[str, Any]:
    """Хвост лог-файла без чтения целиком; усечение всегда явное (B22)."""
    p = Path(path)
    if not p.is_file():
        return {"path": str(p), "missing": True, "truncated": False, "lines": []}
    with p.open("rb") as fh:
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        fh.seek(max(0, size - max_bytes))
        chunk = fh.read(max_bytes)
    truncated = size > max_bytes
    lines = chunk.decode("utf-8", errors="replace").splitlines()
    if truncated and lines:
        lines = lines[1:]  # первая строка обрезана посередине — не показываем кашу
    if len(lines) > max_lines:
        lines = lines[-max_lines:]
        truncated = True
    return {"path": str(p), "missing": False, "truncated": truncated, "lines": lines}


@database_errors
async def get_log_tail(
    session: AsyncSession,
    agent_id: uuid.UUID | str,
    *,
    max_lines: int = 200,
    log_roots: tuple[str, ...] = DEFAULT_LOG_ROOTS,
) -> dict[str, Any]:
    if type(max_lines) is not int or not 1 <= max_lines <= MAX_TAIL_LINES:
        raise SwarmError(ErrorCode.validation_error)
    entry = await _entry(session, agent_id)
    # путь проверяется заново при каждом чтении: записи реестра не доверяем как разрешению
    path = _log_path(entry.log_path, roots=log_roots)
    if path is None:
        return {"agent_id": str(entry.agent_id), "path": None, "missing": True, "truncated": False, "lines": []}
    tail = await asyncio.to_thread(read_tail, path, max_lines=max_lines)
    return {"agent_id": str(entry.agent_id), **tail}


def _pid_workdir(pid: int, *, proc_root: str = "/proc") -> str | None:
    """Рабочий каталог процесса — надёжнее cmdline при повторном использовании pid."""
    try:
        return os.readlink(Path(proc_root) / str(pid) / "cwd")
    except OSError:
        return None


def _append_line(path: Path, line: str) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(line + "\n")


_TASK_STATE_MAP = {
    "queued": "queued",
    "starting": "running",
    "running": "running",
    "waiting": "running",
    "paused": "running",
    "done": "done",
    "failed": "failed",
    "cancelled": "stopped",
}


@database_errors
async def sync_task_status(session: AsyncSession, task_id: uuid.UUID | str, state: Any) -> int:
    """Синк состояния backend-задачи в реестр (точка подключения — `_emit_task` в services/tasks.py).

    Терминальную запись реестра не трогаем: финал, подтверждённый реестром (например, стоп по pid),
    не откатывается поздним событием задачи. Возвращает число обновлённых строк.
    """
    status = _TASK_STATE_MAP.get(state if isinstance(state, str) else "")
    if status is None:
        return 0
    now = await db_now(session)
    rows = (
        await session.scalars(
            select(AgentRegistryEntry).where(
                AgentRegistryEntry.task_id == uuid_of(task_id),
                AgentRegistryEntry.status.notin_(TERMINAL_STATUSES),
            )
        )
    ).all()
    for row in rows:
        row.status = status
        row.heartbeat_at = now
        row.updated_at = now
        if status in TERMINAL_STATUSES and row.finished_at is None:
            row.finished_at = now
        row.revision += 1
    if rows:
        await session.flush()
    return len(rows)


async def _lock_task_target(session: AsyncSession, task_id: uuid.UUID) -> Task:
    """Shared hierarchy: control -> root/task (+ waiters) -> run -> registry.

    Include cancellation's waiter rows before any registry lock. The root lock
    serializes tree mutation; do not enter cancel_task holding registry first.
    """
    from swarmdeck.core.models.core import AgentRun
    from swarmdeck.services import tasks as tasks_service

    await tasks_service._lock_control(session)
    seed = await session.get(Task, task_id, populate_existing=True)
    if seed is None:
        raise SwarmError(ErrorCode.not_found)
    root = await tasks_service._lock_root(session, seed.root_id)
    waiter_ids = await tasks_service._waiter_task_ids(session, {task_id})
    rows = await tasks_service._lock_task_rows(session, root, {task_id, *waiter_ids})
    task = rows[task_id]
    if task.active_run_id is not None:
        await session.get(AgentRun, task.active_run_id, with_for_update=True, populate_existing=True)
    return task


async def _control_entry(session: AsyncSession, agent_id: uuid.UUID | str) -> AgentRegistryEntry:
    seed = await _entry(session, agent_id)
    task_id = seed.task_id
    if task_id is not None:
        await _lock_task_target(session, task_id)
    entry = await _entry(session, agent_id, lock=True)
    if entry.task_id != task_id:
        # Never discover a new task and acquire its lock after registry.
        raise SwarmError(ErrorCode.state_conflict)
    return entry


@database_errors
async def stop(session: AsyncSession, agent_id: uuid.UUID | str) -> dict[str, Any]:
    """Стоп одного агента.

    roy-bash: SIGTERM процессу, чей cwd совпадает с папкой агента; уже умерший — «stopped»
    (отсутствие процесса — подтверждение), сигнатуно отправленному — «stopping».
    backend/scheduler/event-bus: отмена связанной задачи обычной машиной состояний.
    """
    entry = await _control_entry(session, agent_id)
    if entry.status in TERMINAL_STATUSES:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(entry.revision))
    now = await db_now(session)
    if entry.pid is not None:
        workdir = None if entry.log_path is None else str(Path(entry.log_path).parent)
        actual = _pid_workdir(entry.pid)
        if actual is None:
            entry.status = "stopped"  # процесса нет — это подтверждённая остановка, а не предположение
            entry.finished_at = now
        elif workdir is not None and actual == workdir:
            try:
                os.kill(entry.pid, signal.SIGTERM)
            except ProcessLookupError:
                entry.status = "stopped"  # умер между проверкой и сигналом — подтверждённая остановка
                entry.finished_at = now
            else:
                entry.status = "stopping"
        else:
            # pid занят чужим процессом — трогать нельзя; агента считаем потерянным, не остановленным
            raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(entry.revision))
    elif entry.task_id is not None:
        await _stop_via_task(session, entry, now)
    else:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(entry.revision))
    entry.updated_at = now
    entry.revision += 1
    await session.flush()
    return _view(entry, now=now)


async def _stop_via_task(session: AsyncSession, entry: AgentRegistryEntry, now: datetime) -> None:
    # импорт здесь: tasks.py тоже импортирует реестр (точка регистрации в create_task) — цикла нет
    from swarmdeck.services import tasks as tasks_service

    task = await session.scalar(select(Task).where(Task.id == entry.task_id))
    if task is None:
        raise SwarmError(ErrorCode.not_found)
    terminal = {s.value for s in TERMINAL_TASK_STATES}
    if task.state in terminal:
        entry.status = _TASK_STATE_TO_STATUS.get(task.state, "stopped")
        entry.finished_at = entry.finished_at or now
        return
    await tasks_service.cancel_task(
        session, task.id, expected_revision=int_to_rev(task.revision), reason="Остановлено из реестра агентов."
    )
    entry.status = "stopped"
    entry.finished_at = now


@database_errors
async def steer(session: AsyncSession, agent_id: uuid.UUID | str, text: Any) -> dict[str, Any]:
    """Legacy task-scoped enqueue only; stdout logs are not a directive channel.

    Run-bound receipted directives use services.registry_directives instead.
    """
    note = _text(text, limit=MAX_STEER, field="text")
    entry = await _control_entry(session, agent_id)
    if entry.status in TERMINAL_STATUSES:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(entry.revision))
    now = await db_now(session)
    # A stdout log is not an input channel. Legacy task callers keep their
    # task-scoped enqueue; registry/run-bound clients use registry_directives.
    if entry.task_id is None:
        raise SwarmError(ErrorCode.unsupported_feature, message="runtime_no_directive_channel")
    delivered: list[str] = []
    if entry.task_id is not None:
        task_state = await session.scalar(select(Task.state).where(Task.id == entry.task_id))
        if task_state is not None and task_state not in {s.value for s in TERMINAL_TASK_STATES}:
            await steering.add(session, entry.task_id, "steer", note)
            delivered.append("task")
    if not delivered:
        raise SwarmError(ErrorCode.state_conflict, current_revision=int_to_rev(entry.revision))
    entry.last_steer_at = now
    entry.updated_at = now
    entry.revision += 1
    await session.flush()
    return {"agent_id": str(entry.agent_id), "delivered": delivered, "text": note}
