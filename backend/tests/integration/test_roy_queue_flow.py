"""Сквозной тест: step-план и quick_start → roy-очередь → claim → complete → done (PostgreSQL)."""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from sqlalchemy import select

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.roy_control import RoyJobSpec
from swarmdeck.core.models.royal import SwarmPlan
from swarmdeck.roy_control import nodes, queue
from swarmdeck.services import conductor

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=141)
STEPS = [
    {
        "zone": "swarmdeck",
        "prompt": "Проверь очередь",
        "requires": {"ram_mb": 256},
        "role": "coder",
        "model": "ds/test-model",
        "budget": 1.5,
    },
    {
        "zone": "swarmdeck",
        "prompt": "Проверь отчёт",
        "requires": {},
        "role": "reviewer",
        "model": None,
        "budget": 0.5,
    },
]


async def make_node(sessionmaker, *, roles=("swarmdeck",), max_agents=2):
    async with transaction(sessionmaker) as session:
        return await nodes.register(
            session,
            name=f"queue-test-{uuid.uuid4().hex[:10]}",
            host="127.0.0.1",
            api_base="http://127.0.0.1:8000",
            roles=list(roles),
            max_agents=max_agents,
            owner_id=OWNER,
        )


async def make_plan(sessionmaker, steps):
    plan_id = uuid.uuid4()
    plan = {"title": "План очереди", "goal": "Довести оба шага до done", "steps": steps}
    async with transaction(sessionmaker) as session:
        session.add(
            SwarmPlan(
                id=plan_id,
                session_id=None,
                created_by=OWNER,
                status="proposed",
                plan=plan,
                estimated_agents=len(steps),
                estimated_cost_usd=0,
                estimated_minutes=0,
            )
        )
    return plan_id


async def test_step_plan_enqueues_claims_completes_and_is_idempotent(sessionmaker):
    node, _ = await make_node(sessionmaker)
    node_id = uuid.UUID(node["node_id"])
    plan_id = await make_plan(sessionmaker, STEPS)

    async with transaction(sessionmaker) as session:
        launched = await conductor.launch_plan(session, OWNER, plan_id)
    assert len(launched["task_ids"]) == 2

    async with transaction(sessionmaker) as session:
        specs = (await session.scalars(select(RoyJobSpec).order_by(RoyJobSpec.idempotency_key))).all()
        assert len(specs) == 2
        assert {spec.idempotency_key for spec in specs} == {f"{plan_id}:1", f"{plan_id}:2"}
        assert all(spec.wave_id == plan_id for spec in specs)
        assert [spec.role for spec in specs] == ["coder", "reviewer"]
        assert [spec.budget_limit for spec in specs] == [Decimal("1.5"), Decimal("0.5")]
        assert len((await session.scalars(select(Task))).all()) == 2

    for _ in range(2):
        async with transaction(sessionmaker) as session:
            claimed = await queue.claim(session, node_id=node_id)
        assert claimed.job is not None
        async with transaction(sessionmaker) as session:
            completed = await queue.complete(
                session,
                job_id=uuid.UUID(claimed.job["job_id"]),
                node_id=node_id,
                lease_epoch=claimed.job["lease_epoch"],
                state="done",
                result={"ok": True},
            )
        assert completed["state"] == "done"

    async with transaction(sessionmaker) as session:
        states = (await session.scalars(select(Task.state).order_by(Task.created_at))).all()
    assert states == ["done", "done"]

    # повторный запуск возвращает те же задачи и не плодит строки
    async with transaction(sessionmaker) as session:
        again = await conductor.launch_plan(session, OWNER, plan_id)
    assert sorted(again["task_ids"]) == sorted(launched["task_ids"])
    async with transaction(sessionmaker) as session:
        assert len((await session.scalars(select(RoyJobSpec))).all()) == 2
        assert len((await session.scalars(select(Task))).all()) == 2


async def test_quick_start_creates_roy_job_spec_for_auto_role(sessionmaker):
    node, _ = await make_node(sessionmaker)
    node_id = uuid.UUID(node["node_id"])

    async with transaction(sessionmaker) as session:
        started = await conductor.quick_start(session, OWNER, "быстрая задача владельца")
    job_id = uuid.UUID(started["task_id"])

    async with transaction(sessionmaker) as session:
        spec = await session.scalar(select(RoyJobSpec).where(RoyJobSpec.task_id == job_id))
        task = await session.scalar(select(Task).where(Task.id == job_id))
    assert spec is not None and spec.role == "researcher" and spec.zone == "swarmdeck"
    assert spec.owner_id == OWNER
    assert task is not None and task.state == "queued" and task.role == "researcher"

    async with transaction(sessionmaker) as session:
        claimed = await queue.claim(session, node_id=node_id)
    assert claimed.job is not None and claimed.job["job_id"] == str(job_id)