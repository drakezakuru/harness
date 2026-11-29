"""Метрики roy-очереди на плотном режиме (L8-METRICS × L8-DENSE).

Проверка вынесена из `test_dense_queue.py` в отдельный файл: обеими ветками тот файл
добавлялся независимо, и общий add/add-конфликт мешал интеграции. Здесь сохранён тот же
сценарий (завершение и отмена лёгких задач освобождают слоты) и добавлена проверка, что
обе задачи — успешная и отменённая — оставили по строке `task_metrics`.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from swarmdeck.core.db import transaction
from swarmdeck.core.models.roy_control import RoyNode
from swarmdeck.core.models.task_metrics import TaskMetricsRow
from swarmdeck.roy_control import nodes, queue

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=101)


async def make_node(sessionmaker, *, max_agents=1, max_light_agents=2):
    async with transaction(sessionmaker) as session:
        node, _secret = await nodes.register(
            session,
            name="chi1",
            host="127.0.0.1",
            api_base="http://127.0.0.1:8001",
            roles=["swarmdeck"],
            max_agents=max_agents,
            max_light_agents=max_light_agents,
            owner_id=OWNER,
        )
    return node


async def enqueue(sessionmaker, prompt):
    async with transaction(sessionmaker) as session:
        return await queue.enqueue(session, prompt=prompt, owner_id=OWNER, runtime="in-process")


async def claim(sessionmaker, node):
    async with transaction(sessionmaker) as session:
        return await queue.claim(
            session, node_id=uuid.UUID(node["node_id"]), capacity={}
        )


async def node_row(sessionmaker, node):
    async with transaction(sessionmaker) as session:
        return await session.scalar(
            select(RoyNode).where(RoyNode.node_id == uuid.UUID(node["node_id"]))
        )


async def test_complete_and_cancel_release_light_slot_and_record_metrics(sessionmaker):
    node = await make_node(sessionmaker)
    job = await enqueue(sessionmaker, "лёгкая")
    taken = await claim(sessionmaker, node)
    assert (await node_row(sessionmaker, node)).active_light_slots == 1
    async with transaction(sessionmaker) as session:
        await queue.complete(
            session,
            job_id=uuid.UUID(job["job_id"]),
            node_id=uuid.UUID(node["node_id"]),
            lease_epoch=taken.job["lease_epoch"],
            state="done",
            result={"ok": True},
        )
    assert (await node_row(sessionmaker, node)).active_light_slots == 0

    job2 = await enqueue(sessionmaker, "лёгкая 2")
    await claim(sessionmaker, node)
    assert (await node_row(sessionmaker, node)).active_light_slots == 1
    async with transaction(sessionmaker) as session:
        await queue.cancel(session, job_id=uuid.UUID(job2["job_id"]))
    assert (await node_row(sessionmaker, node)).active_light_slots == 0

    async with transaction(sessionmaker) as session:
        metrics = (await session.scalars(select(TaskMetricsRow))).all()
    assert {str(row.task_id): row.state for row in metrics} == {
        job["job_id"]: "done",
        job2["job_id"]: "cancelled",
    }
