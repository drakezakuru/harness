"""Рабочий цикл как участник барьера СТОП (C15, участник `agent_runtime`): подтверждает, что циклы агентов в процессе остановлены.

Без этого обязательный участник `agent_runtime` оставался «не настроенным», барьер всегда заканчивался `degraded`, а снять
СТОП было нельзя. Подтверждает только лидер (иначе второй процесс без живых запусков сообщил бы «остановлено» за первый).
Живые циклы после СТОП сами заканчиваются на следующем heartbeat (система на паузе); не закончились за `grace` — отменяются
принудительно. Пока есть живые запуски, подтверждение `degraded` с их id.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from collections.abc import Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.runtime.actuator import InProcessActuator
from swarmdeck.runtime.composite import CompositeActuator
from swarmdeck.runtime.sandbox import SandboxActuator
from swarmdeck.services import orchestrator, stop
from swarmdeck.wire.c15_system import AckState, StopBarrier

log = logging.getLogger("swarmdeck.runtime.stop")
PARTICIPANT = "agent_runtime"
SANDBOX_PARTICIPANT = "sandbox_actuator"  # без hostctl песочниц нет, подтверждает тот же лидер (`runtime/local_host.py`)


class RuntimeStopParticipant:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        actuator: InProcessActuator | CompositeActuator,
        *,
        leadership: Callable[[], orchestrator.Leadership | None],
        interval: float = 0.5,
        grace: float = 8.0,
        local_sandbox_actuator: bool = False,
        sandbox: SandboxActuator | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._sm, self._actuator, self._leadership = sessionmaker, actuator, leadership
        self._interval, self._grace, self._clock = interval, grace, clock
        self._local_sandbox = local_sandbox_actuator
        self._sandbox = sandbox
        self._sandbox_pending_since: float | None = None
        self._pending_since: float | None = None
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Участник готов подтверждать: до этого барьер честно считает его ненастроенным (degraded)."""
        async with transaction(self._sm) as session:
            await stop.configure_participant(session, PARTICIPANT, configured=True)
            if self._local_sandbox or self._sandbox is not None:
                await stop.configure_participant(session, SANDBOX_PARTICIPANT, configured=True)
        self._task = asyncio.get_running_loop().create_task(self._run())

    def poke(self) -> None:
        self._wake.set()

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def tick(self) -> StopBarrier | None:
        """Один проход: возвращает барьер, если подтверждение отправлено или изменено; иначе None."""
        lead = self._leadership()
        if lead is None:
            return None
        async with transaction(self._sm) as session:
            barrier = (await stop.get_system_snapshot(session)).stop_barrier
        if barrier is not None and self._local_sandbox and SANDBOX_PARTICIPANT in barrier.required_participants:
            await self._ack_no_sandboxes(lead, barrier)
        if barrier is not None and self._sandbox is not None and SANDBOX_PARTICIPANT in barrier.required_participants:
            await self._ack_sandboxes(lead, barrier, self._sandbox)
        if barrier is None or SANDBOX_PARTICIPANT not in barrier.required_participants:
            self._sandbox_pending_since = None
        if barrier is None or PARTICIPANT not in barrier.required_participants:
            self._pending_since = None
            return None
        live = self._actuator.live_run_ids()
        if live:
            now = self._clock()
            self._pending_since = now if self._pending_since is None else self._pending_since
            if now - self._pending_since >= self._grace:
                await self._actuator.shutdown()  # не успели закончиться сами: отмена цикла — это и есть остановка запуска
                live = self._actuator.live_run_ids()
        else:
            self._pending_since = None
        state = AckState.degraded if live else AckState.stopped
        refs = sorted(live)
        current = next(
            (a for a in barrier.acks if a.participant == PARTICIPANT and a.stop_epoch == barrier.stop_epoch), None
        )
        if current is not None and current.state == state and sorted(current.pending_refs) == refs:
            return None
        async with transaction(self._sm) as session:
            # представление процесса о лидерстве могло устареть (пауза процесса, потерянный lease): подтверждает только действующий лидер,
            # иначе процесс без живых запусков закрыл бы барьер, пока у нового лидера они идут; блокировка держит lease до конца транзакции
            if not await orchestrator.holds_leadership(session, lead, lock=True):
                return None
            return await stop.acknowledge(
                session, participant=PARTICIPANT, barrier_id=uuid.UUID(barrier.barrier_id),
                stop_epoch=int(barrier.stop_epoch), state=state, pending_refs=[uuid.UUID(r) for r in refs],
            )

    async def _ack_sandboxes(self, lead: orchestrator.Leadership, barrier: StopBarrier, sandbox: SandboxActuator) -> None:
        """Подтверждение по факту: контейнеры берутся из Docker, а не из памяти процесса (после перезапуска её нет).
        Не завершились за `grace` — убираются; не удалось узнать или убрать — `degraded`, а не «остановлено»."""
        try:
            refs = sorted({item.run_id for item in await sandbox.list_containers() if item.run_id})
            if refs:
                now = self._clock()
                self._sandbox_pending_since = now if self._sandbox_pending_since is None else self._sandbox_pending_since
                if now - self._sandbox_pending_since >= self._grace:
                    await sandbox.shutdown()
                    refs = sorted({item.run_id for item in await sandbox.list_containers() if item.run_id})
            else:
                self._sandbox_pending_since = None
            state = AckState.degraded if refs else AckState.stopped
        except Exception as exc:  # noqa: BLE001 — не знаем, что запущено: «остановлено» сказать нельзя
            log.error("песочницы: инвентарь недоступен при СТОП: %s", type(exc).__name__)
            return
        current = next(
            (a for a in barrier.acks if a.participant == SANDBOX_PARTICIPANT and a.stop_epoch == barrier.stop_epoch), None
        )
        if current is not None and current.state == state and sorted(current.pending_refs) == refs:
            return
        async with transaction(self._sm) as session:
            if not await orchestrator.holds_leadership(session, lead, lock=True):
                return
            await stop.acknowledge(
                session, participant=SANDBOX_PARTICIPANT, barrier_id=uuid.UUID(barrier.barrier_id),
                stop_epoch=int(barrier.stop_epoch), state=state, pending_refs=[uuid.UUID(r) for r in refs],
            )

    async def _ack_no_sandboxes(self, lead: orchestrator.Leadership, barrier: StopBarrier) -> None:
        """Режим без hostctl: песочницы не запускаются вовсе, останавливать нечего."""
        done = any(
            a.participant == SANDBOX_PARTICIPANT and a.stop_epoch == barrier.stop_epoch and a.state == AckState.stopped
            for a in barrier.acks
        )
        if done:
            return
        async with transaction(self._sm) as session:
            if not await orchestrator.holds_leadership(session, lead, lock=True):
                return
            await stop.acknowledge(
                session, participant=SANDBOX_PARTICIPANT, barrier_id=uuid.UUID(barrier.barrier_id),
                stop_epoch=int(barrier.stop_epoch), state=AckState.stopped, pending_refs=[],
            )

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — сбой одного прохода не должен останавливать подтверждения
                log.error("рабочий цикл: сбой подтверждения СТОП: %s", type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self._interval):
                    await self._wake.wait()
            self._wake.clear()
