"""C15: подтверждение STOP по живым broker-сессиям."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.browser import BrowserSessionRow
from swarmdeck.core.models.stop import StopAck
from swarmdeck.core.models.stop import StopBarrier as StopBarrierRow
from swarmdeck.services import stop
from swarmdeck.wire.c15_system import AckState, StopBarrier


class BrowserStopParticipant:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession]) -> None:
        self._sessionmaker = sessionmaker

    async def start(self) -> None:
        async with transaction(self._sessionmaker) as session:
            await stop.configure_participant(session, "browser_broker", configured=True)

    async def acknowledge(self, barrier_id: uuid.UUID, stop_epoch: int) -> StopBarrier:
        async with transaction(self._sessionmaker) as session:
            refs = list(
                (
                    await session.scalars(
                        select(BrowserSessionRow.session_id).where(
                            BrowserSessionRow.state.not_in(("lost", "closing", "closed"))
                        )
                    )
                ).all()
            )
            return await stop.acknowledge(
                session,
                participant="browser_broker",
                barrier_id=barrier_id,
                stop_epoch=stop_epoch,
                state=AckState.degraded if refs else AckState.stopped,
                pending_refs=refs,
            )

    async def tick(self) -> StopBarrier | None:
        async with transaction(self._sessionmaker) as session:
            barrier = await session.scalar(
                select(StopBarrierRow)
                .where(StopBarrierRow.resumed_at.is_(None))
                .order_by(StopBarrierRow.requested_at.desc())
                .limit(1)
            )
            if barrier is None:
                return None
            refs = list(
                (
                    await session.scalars(
                        select(BrowserSessionRow.session_id).where(
                            BrowserSessionRow.state.not_in(("lost", "closing", "closed"))
                        )
                    )
                ).all()
            )
            refs.sort()
            state = AckState.degraded if refs else AckState.stopped
            existing = await session.get(StopAck, (barrier.barrier_id, "browser_broker"))
            if existing is not None and existing.state == state.value and existing.pending_refs == refs:
                return None
            barrier_id, stop_epoch = barrier.barrier_id, barrier.stop_epoch
        return await self.acknowledge(barrier_id, stop_epoch)
