"""Управление запущенным harness (B3): доставка и ПРИМЕНЕНИЕ указаний владельца под точным fence запуска, физическое состояние.

`task_overrides.consumed_at` исторически ставит чтение (`take_pending`) — это не доказательство применения. Здесь три раздельных
факта: accepted (строка `task_overrides`), delivered (`harness_override_evidence`, на точный запуск) и applied (одна запись на
указание; пишется только по ACK запуска, чей чекпоинт уже содержит указание). Только после applied `pending` становится false.
Запуск обязан быть действующим (токен, аренда, эпохи): поздний ACK старого/отозванного запуска отвергается `stale_run` и никого
не закрывает. Логическое состояние (Task) и физическое (запуск/квитанция quiescence) отдаются отдельно. Токен нигде не хранится.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from concurrent.futures import CancelledError
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from swarmdeck.core.models.core import AgentRun, Task
from swarmdeck.core.models.harness_control import HarnessOverrideEvidence
from swarmdeck.core.models.royal import TaskOverride
from swarmdeck.services import harness_bindings, harness_context, tasks
from swarmdeck.services.common import database_errors
from swarmdeck.wire.errors import ErrorCode, SwarmError

LOGGER = logging.getLogger(__name__)
MAX_ACK = 100
_ENDED = ("finished", "failed", "cancelled", "lost")
# Физическое состояние, после которого поток событий может закончиться (больше ничего не исполняется).
SETTLED_PHYSICAL = frozenset({"none", "not_entered", "quiescent"})


@dataclass(frozen=True)
class Delivered:
    override_id: uuid.UUID
    kind: str
    text: str


async def _authorize(session: AsyncSession, task_id: uuid.UUID, run_id: uuid.UUID, run_token: str) -> Task:
    """control → дерево → допуск запуска (тот же, что у harness_children)."""
    from swarmdeck.services.leases import _authorize_run_locked

    control = await tasks._lock_control(session)
    _, rows = await tasks._lock_task_tree(session, task_id)
    task = rows[task_id]
    if not harness_context.is_harness(task.params):
        raise SwarmError(ErrorCode.unsupported_feature)
    await _authorize_run_locked(session, control, task, run_id, run_token, allow_starting=False)
    return task


@database_errors
async def deliver(session: AsyncSession, *, task_id: uuid.UUID, run_id: uuid.UUID, run_token: str) -> tuple[Delivered, ...]:
    """Указания, ещё не применённые ни одним запуском, — этому запуску; доставка фиксируется (повтор безопасен).

    Чтение не меняет `consumed_at`: оно не равно применению. Указание, доставленное прежнему запуску, но не применённое им
    (падение до чекпоинта), доставляется текущему."""
    await _authorize(session, task_id, run_id, run_token)
    applied = select(HarnessOverrideEvidence.override_id).where(
        HarnessOverrideEvidence.task_id == task_id, HarnessOverrideEvidence.phase == "applied")
    rows = (await session.scalars(select(TaskOverride).where(TaskOverride.task_id == task_id, TaskOverride.id.not_in(applied))
                                  .order_by(TaskOverride.created_at, TaskOverride.id))).all()
    if rows:
        run = await session.get(AgentRun, run_id)
        if run is None:
            raise SwarmError(ErrorCode.stale_run)
        await session.execute(pg_insert(HarnessOverrideEvidence).values([
            dict(override_id=r.id, phase="delivered", task_id=task_id, run_id=run_id, attempt_no=run.attempt_no,
                 run_epoch=run.run_epoch) for r in rows]).on_conflict_do_nothing())
    return tuple(Delivered(r.id, r.kind, r.text) for r in rows)


@database_errors
async def acknowledge_applied(session: AsyncSession, *, task_id: uuid.UUID, run_id: uuid.UUID, run_token: str,
                              override_ids: list[uuid.UUID]) -> int:
    """ACK применения: запись `applied` на точный запуск (и только если указание ему доставлено), затем `consumed_at`.

    Возвращает число НОВЫХ применений; повтор того же ACK — 0, не ошибка. Чужое/недоставленное указание — `not_found`."""
    ids = list(dict.fromkeys(override_ids))
    if not ids or len(ids) > MAX_ACK:
        raise SwarmError(ErrorCode.validation_error)
    await _authorize(session, task_id, run_id, run_token)
    run = await session.get(AgentRun, run_id)
    if run is None:
        raise SwarmError(ErrorCode.stale_run)
    delivered = set((await session.scalars(select(HarnessOverrideEvidence.override_id).where(
        HarnessOverrideEvidence.override_id.in_(ids), HarnessOverrideEvidence.task_id == task_id,
        HarnessOverrideEvidence.phase == "delivered", HarnessOverrideEvidence.run_id == run_id))).all())
    if delivered != set(ids):
        raise SwarmError(ErrorCode.not_found)
    inserted = (await session.execute(pg_insert(HarnessOverrideEvidence).values([
        dict(override_id=i, phase="applied", task_id=task_id, run_id=run_id, attempt_no=run.attempt_no, run_epoch=run.run_epoch)
        for i in ids]).on_conflict_do_nothing().returning(HarnessOverrideEvidence.override_id))).all()
    await session.execute(TaskOverride.__table__.update().where(
        TaskOverride.id.in_(ids), TaskOverride.consumed_at.is_(None)).values(consumed_at=func.now()))
    if inserted:
        from swarmdeck.services import harness_events

        await harness_events.project(session, run_id=run_id, kind="steer_applied", source="server",
                                     summary=f"применено указаний владельца: {len(inserted)}")
    return len(inserted)


def physical_state(runs: list[AgentRun]) -> dict[str, Any]:
    """Физическое состояние последней попытки отдельно от логического состояния задачи.

    running/stopping — runtime может ещё исполняться; unknown — запуск завершён, но отсутствие runtime не подтверждено
    квитанцией; quiescent — подтверждено actuator (точная квитанция + выход + пустая инвентаризация); not_entered — квитанции
    нет, runtime не входил. Любая более ранняя попытка с неподтверждённой квитанцией тоже делает состояние `unknown`."""
    if not runs:
        return {"state": "none", "run_id": None, "attempt_no": None}
    ordered = sorted(runs, key=lambda r: r.attempt_no)
    for old in ordered[:-1]:
        data = (old.adapter or {}).get(harness_bindings.NAMESPACE)
        if isinstance(data, dict) and data.get("state") != "quiescent":
            return {"state": "unknown", "run_id": str(old.run_id), "attempt_no": old.attempt_no}
    last = ordered[-1]
    data = (last.adapter or {}).get(harness_bindings.NAMESPACE)
    rid, no = str(last.run_id), last.attempt_no
    if not isinstance(data, dict):
        state = "not_entered" if last.status in _ENDED else "starting" if last.status == "starting" else (
            "running" if last.status == "running" else "stopping")
        return {"state": state, "run_id": rid, "attempt_no": no}
    if data.get("state") == "quiescent":
        return {"state": "quiescent", "run_id": rid, "attempt_no": no}
    if data.get("state") == "bound":
        state = "not_entered" if last.status in _ENDED else "stopping" if last.status == "stopping" else "starting"
        return {"state": state, "run_id": rid, "attempt_no": no}
    if last.status in ("starting", "running"):
        return {"state": "running", "run_id": rid, "attempt_no": no}
    return {"state": "stopping" if last.status == "stopping" else "unknown", "run_id": rid, "attempt_no": no}


async def control_view(session: AsyncSession, *, owner_id: uuid.UUID, task_id: uuid.UUID) -> dict[str, Any]:
    """Логическое и физическое состояние задачи отдельно + доказательства указаний (owner-scoped)."""
    task = await tasks.require_owner(session, task_id, owner_id)
    runs = list((await session.scalars(select(AgentRun).where(AgentRun.task_id == task.id)
                                       .execution_options(populate_existing=True))).all())
    return {"task_id": str(task.id), "logical": {"state": task.state, "revision": task.revision},
            "physical": physical_state(runs)}


# --- мосты потока runtime одного запуска (токен живёт только в памяти объекта) ----------------------------------------------------

class _Bridge:
    def __init__(self, sessionmaker, loop, *, task_id: uuid.UUID, run_id: uuid.UUID, run_token: str, timeout: float = 60.0) -> None:
        self._sm, self._loop, self._task, self._run, self._token, self._timeout = sessionmaker, loop, task_id, run_id, run_token, timeout

    def _call(self, coro):
        from sqwidix.port import ToolError

        try:
            future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        except RuntimeError:
            coro.close()
            raise ToolError("управление запуском недоступно") from None
        try:
            return future.result(self._timeout)
        except SwarmError as exc:
            raise ToolError(f"сервер отказал: {exc.code.value}") from None
        except (TimeoutError, CancelledError, RuntimeError) as exc:
            future.cancel()
            raise ToolError(f"сбой управления запуском: {type(exc).__name__}") from None


class SteerBridge(_Bridge):
    """Реализация `harness.loop.SteerTransport`: fetch → `deliver`, applied → `acknowledge_applied` (каждый вызов — своя транзакция)."""

    def fetch(self):
        from sqwidix.loop import SteerItem

        from swarmdeck.core.db import transaction

        async def go():
            async with transaction(self._sm) as session:
                return await deliver(session, task_id=self._task, run_id=self._run, run_token=self._token)

        return tuple(SteerItem(str(d.override_id), d.kind, d.text) for d in self._call(go()))

    def applied(self, override_ids) -> None:
        ids = [uuid.UUID(i) for i in override_ids]
        if not ids:
            return

        from swarmdeck.core.db import transaction

        async def go():
            async with transaction(self._sm) as session:
                return await acknowledge_applied(session, task_id=self._task, run_id=self._run, run_token=self._token,
                                                 override_ids=ids)

        self._call(go())


class EventBridge(_Bridge):
    """Наблюдатель журнала шагов runtime: каждая строка → событие общего журнала по стабильному (run, runtime, seq).

    Сбой одной записи не ломает запуск; `sync_log` после выхода потока дописывает всё недостающее (дедупликация по ключу)."""

    def emit(self, seq: int | None, kind: str, summary: str, *, source: str = "runtime") -> None:
        if kind == "steer_applied":  # единая проекция steer_applied идёт из acknowledge_applied (source="server")
            return
        from swarmdeck.core.db import transaction
        from swarmdeck.services import harness_events

        async def go():
            async with transaction(self._sm) as session:
                await harness_events.project(
                    session, run_id=self._run, kind=kind,
                    summary=summary[:harness_events.SUMMARY_MAX],
                    source=source, source_seq=seq,
                )

        try:
            self._call(go())
        except Exception as exc:  # noqa: BLE001 — недостающее допишет sync_log
            LOGGER.debug("Runtime event projection failed for sequence %s (%s)", seq, type(exc).__name__)


async def sync_session_log(sessionmaker, run_id: uuid.UUID, session_jsonl) -> int:
    """Идемпотентно спроецировать строки `session.jsonl` запуска (номер строки = source_seq). Возвращает число новых событий."""
    import asyncio
    import json
    from pathlib import Path

    from sqwidix.session import describe_step

    from swarmdeck.core.db import transaction
    from swarmdeck.services import harness_events

    try:
        raw = await asyncio.to_thread(Path(session_jsonl).read_bytes)
    except OSError:
        return 0
    # нумерация — по физическим строкам '\n' (как у писателя Session): str.splitlines() режет ещё по U+2028, \x0c и др.
    lines = raw.split(b"\n")
    if lines and lines[-1] == b"":
        lines.pop()
    created = 0
    for number, line in enumerate(lines, 1):
        try:
            record = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        kind, text = describe_step(record if isinstance(record, dict) else {})
        if kind == "steer_applied":
            continue
        try:  # одна непроецируемая строка не должна терять все последующие (транзакция — на строку)
            async with transaction(sessionmaker) as session:
                created += (await harness_events.project(session, run_id=run_id, kind=kind, summary=text, source="runtime",
                                                         source_seq=number)).created
        except SwarmError:
            continue
    return created


async def finish_projected_session(sessionmaker, run_id: uuid.UUID) -> bool:
    """Закрыть журнальную сессию запуска, если задача уже терминальна (иначе она закроется позже). Исход берётся из Task."""
    from swarmdeck.core.db import transaction
    from swarmdeck.core.models.journal import SessionRun
    from swarmdeck.services import journal

    async with transaction(sessionmaker) as session:
        sid = await session.scalar(select(SessionRun.session_id).where(SessionRun.run_id == run_id))
        if sid is None:
            return False
        try:
            await journal.finish_session_from_task(session, sid)
        except SwarmError:
            return False
        return True
