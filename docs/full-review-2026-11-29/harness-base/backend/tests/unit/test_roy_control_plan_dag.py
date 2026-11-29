"""Очередь роя: зависимости, capabilities и retry 2×1/2 минуты (a14-plan-dag)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select, text

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.roy_control import nodes, queue

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=202)


async def make_node(sessionmaker, *, name="chi1", roles=("swarmdeck",), max_agents=4):
    async with transaction(sessionmaker) as session:
        return await nodes.register(
            session,
            name=name,
            host="127.0.0.1",
            api_base="http://127.0.0.1:8000",
            roles=list(roles),
            max_agents=max_agents,
            owner_id=OWNER,
        )


async def enqueue(sessionmaker, prompt="сделай задачу", **kwargs):
    async with transaction(sessionmaker) as session:
        return await queue.enqueue(session, prompt=prompt, owner_id=OWNER, **kwargs)


async def claim(sessionmaker, node, **capacity):
    async with transaction(sessionmaker) as session:
        return await queue.claim(
            session, node_id=uuid.UUID(node["node_id"]), capacity=capacity
        )


async def force_due(owner_sessionmaker, job_id: str) -> None:
    async with owner_sessionmaker() as session:
        await session.execute(
            text("UPDATE tasks SET run_now_at = now() - interval '1 second' WHERE id = :id"),
            {"id": uuid.UUID(job_id)},
        )
        await session.commit()


async def test_claim_waits_for_dependencies_done(sessionmaker):
    node, _ = await make_node(sessionmaker)
    first = await enqueue(sessionmaker, "шаг 1")
    second = await enqueue(
        sessionmaker, "шаг 2", depends_on=[first["job_id"]]
    )

    taken = await claim(sessionmaker, node)
    assert taken.job is not None and taken.job["job_id"] == first["job_id"]

    blocked = await claim(sessionmaker, node)
    assert blocked.job is None and blocked.reason == "dependencies_pending"

    async with transaction(sessionmaker) as session:
        await queue.complete(
            session,
            job_id=uuid.UUID(first["job_id"]),
            node_id=uuid.UUID(node["node_id"]),
            lease_epoch=taken.job["lease_epoch"],
            state="done",
            result={"ok": True},
        )

    released = await claim(sessionmaker, node)
    assert released.job is not None and released.job["job_id"] == second["job_id"]
    assert released.job["depends_on"] == [first["job_id"]]


async def test_claim_requires_node_capabilities(sessionmaker):
    without_gpu, _ = await make_node(sessionmaker, name="no-gpu", roles=("swarmdeck",))
    job = await enqueue(sessionmaker, "посчитай на GPU", capabilities=["gpu"])

    refused = await claim(sessionmaker, without_gpu)
    assert refused.job is None and refused.reason == "insufficient_capabilities"

    with_gpu, _ = await make_node(
        sessionmaker, name="with-gpu", roles=("swarmdeck", "gpu")
    )
    taken = await claim(sessionmaker, with_gpu)
    assert taken.job is not None and taken.job["job_id"] == job["job_id"]
    assert taken.job["capabilities"] == ["gpu"]


async def test_retry_two_times_with_delays_then_failed(sessionmaker, owner_sessionmaker):
    node, _ = await make_node(sessionmaker)
    job = await enqueue(sessionmaker, "падает")
    job_id = uuid.UUID(job["job_id"])

    for expected_retry, min_delay, max_delay in ((1, 50, 80), (2, 110, 150)):
        taken = await claim(sessionmaker, node)
        assert taken.job is not None and taken.job["job_id"] == job["job_id"]

        async with transaction(sessionmaker) as session:
            retried = await queue.complete(
                session,
                job_id=job_id,
                node_id=uuid.UUID(node["node_id"]),
                lease_epoch=taken.job["lease_epoch"],
                state="failed",
                result={"reason": "boom"},
            )
        assert retried["state"] == "queued"
        assert retried["retry_count"] == expected_retry
        assert retried["run_now_at"] is not None

        async with transaction(sessionmaker) as session:
            run_now_at = await session.scalar(select(Task.run_now_at).where(Task.id == job_id))
        delay = (run_now_at - datetime.now(UTC)).total_seconds()
        assert min_delay <= delay <= max_delay

        # задержка не должна блокировать проверку: сдвигаем срок в прошлое
        await force_due(owner_sessionmaker, job["job_id"])

    taken = await claim(sessionmaker, node)
    assert taken.job is not None and taken.job["job_id"] == job["job_id"]
    async with transaction(sessionmaker) as session:
        failed = await queue.complete(
            session,
            job_id=job_id,
            node_id=uuid.UUID(node["node_id"]),
            lease_epoch=taken.job["lease_epoch"],
            state="failed",
            result={"reason": "boom"},
        )
        task = await session.scalar(select(Task).where(Task.id == job_id))
        spec = await session.scalar(
            text("SELECT retry_count FROM roy_job_specs WHERE task_id = :id"),
            {"id": job_id},
        )

    assert failed["state"] == "failed" and failed["retry_count"] == 2
    assert task.state == "failed" and task.result == {"reason": "boom"}
    assert spec == 2