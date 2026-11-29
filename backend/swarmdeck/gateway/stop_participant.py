"""Участие шлюза в барьере СТОП (C15): увидев активный барьер, шлюз закрывает живые вызовы, дожидается их расчётов
и подтверждает `stopped`; если что-то осталось нерассчитанным — `degraded` с перечнем `pending_refs`."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import ExternalOperation
from swarmdeck.gateway.relay import Gateway
from swarmdeck.services import stop
from swarmdeck.wire.c15_system import AckState, StopBarrier

PARTICIPANT = "gateway"
log = logging.getLogger("swarmdeck.gateway")


class GatewayStopParticipant:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession],
        gateway: Gateway,
        *,
        interval: float = 0.5,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._gateway = gateway
        self._interval = interval
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Шлюз готов подтверждать СТОП: до этого барьер честно считает его ненастроенным (degraded)."""
        async with transaction(self._sessionmaker) as session:
            await stop.configure_participant(session, PARTICIPANT, configured=True)
        self._task = asyncio.get_running_loop().create_task(self._run())

    def poke(self) -> None:
        """Проснуться немедленно (после создания барьера в этом же процессе)."""
        self._wake.set()

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def tick(self) -> StopBarrier | None:
        """Один проход: возвращает барьер, если подтверждение отправлено или изменено; иначе None."""
        async with transaction(self._sessionmaker) as session:
            barrier = (await stop.get_system_snapshot(session)).stop_barrier
        if barrier is None or PARTICIPANT not in barrier.required_participants:
            return None
        pending = await self._gateway.stop_calls("stop")
        if pending:
            pending = await self._forget_closed(pending)
        state = AckState.degraded if pending else AckState.stopped
        refs = sorted(str(ref) for ref in pending)
        current = next(
            (a for a in barrier.acks if a.participant == PARTICIPANT and a.stop_epoch == barrier.stop_epoch), None
        )
        if current is not None and current.state == state and sorted(current.pending_refs) == refs:
            return None
        async with transaction(self._sessionmaker) as session:
            return await stop.acknowledge(
                session,
                participant=PARTICIPANT,
                barrier_id=uuid.UUID(barrier.barrier_id),
                stop_epoch=int(barrier.stop_epoch),
                state=state,
                pending_refs=pending,
            )

    async def _forget_closed(self, pending: list[uuid.UUID]) -> list[uuid.UUID]:
        """Нерассчитанный вызов остаётся в реестре до перезапуска, даже если сверка уже закрыла операцию в БД.
        Забываются только операции, которые БД считает завершёнными (`succeeded`/`failed`); неясное остаётся в `pending_refs`."""
        registry = self._gateway.registry
        unsettled = registry.unsettled()
        if not unsettled:
            return pending
        async with transaction(self._sessionmaker) as session:
            closed = set(
                (
                    await session.scalars(
                        select(ExternalOperation.operation_id).where(
                            ExternalOperation.operation_id.in_(set(unsettled.values())),
                            ExternalOperation.state.in_(("succeeded", "failed")),
                        )
                    )
                ).all()
            )
        for attempt_id, operation_id in unsettled.items():
            if operation_id in closed:
                registry.forget_unsettled(attempt_id)
        return registry.pending_refs()

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 — сбой одного прохода не должен останавливать подтверждения
                log.error("шлюз: сбой подтверждения СТОП: %s", type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self._interval):
                    await self._wake.wait()
            self._wake.clear()
