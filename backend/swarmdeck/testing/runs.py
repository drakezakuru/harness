"""Подготовка запуска агента для тестов (синтетика): диспетчеризация разрешена, run стартовал, токен выдан."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import LeaderLease
from swarmdeck.services import leases, system, tasks
from swarmdeck.testing.factories import digest
from swarmdeck.testing.hosts import prepare_host


@dataclass(frozen=True)
class RunHandle:
    task_id: str
    run_id: str
    run_token: str = field(repr=False)
    holder_id: uuid.UUID
    owner_id: uuid.UUID


async def make_dispatch_ready(
    sessionmaker: async_sessionmaker[AsyncSession], holder_id: uuid.UUID, *, leader_epoch: int = 7
) -> None:
    """Лидер оркестратора, `dispatch_ready=true`, пул ресурсов и действующая готовность сети (синтетический хост)."""
    async with transaction(sessionmaker) as session:
        session.add(
            LeaderLease(
                name="orchestrator",
                holder_id=holder_id,
                leader_epoch=leader_epoch,
                expires_at=datetime.now(UTC) + timedelta(hours=1),
                revision=1,
            )
        )
        await session.flush()
        control = await system.get_system_control(session)
        await system.set_dispatch_ready(session, expected_revision=control.revision, ready=True)
        await prepare_host(session)


async def start_run(
    sessionmaker: async_sessionmaker[AsyncSession],
    *,
    goal: str = "Синтетическая задача",
    holder_id: uuid.UUID | None = None,
    owner_id: uuid.UUID | None = None,
    first_heartbeat: bool = True,
    prepare_dispatch: bool = True,
    capabilities: tuple[str, ...] = ("task.control", "children.spawn"),
) -> RunHandle:
    """Создаёт задачу и стартует run; при `first_heartbeat` задача уже в `running`."""
    holder = holder_id or uuid.uuid4()
    owner = owner_id or uuid.uuid4()
    if prepare_dispatch:
        await make_dispatch_ready(sessionmaker, holder)
    async with transaction(sessionmaker) as session:
        created = await tasks.create_task(session, goal=goal, created_by=owner)
        started = await leases.start_task(
            session,
            created.task_id,
            expected_revision=created.revision,
            holder_id=holder,
            prompt_bundle_id=uuid.uuid4(),
            adapter_digest=digest("test-adapter"),
            capabilities=capabilities,
        )
        if first_heartbeat:
            await leases.heartbeat(session, started.run_token)
    return RunHandle(created.task_id, started.run_id, started.run_token, holder, owner)


async def task_revision(sessionmaker: async_sessionmaker[AsyncSession], task_id: str) -> str:
    async with transaction(sessionmaker) as session:
        return (await tasks.get_task_snapshot(session, task_id)).revision
