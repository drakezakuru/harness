"""Карантин: 3 неудачи подряд → запись, Главный предлагает новый план; сбой модели не теряет запись (PostgreSQL)."""

import json
import uuid

import httpx
import pytest
from sqlalchemy import select

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.royal import SwarmPlan, TaskQuarantine
from swarmdeck.services import conductor, quarantine, tasks

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=78)
PLAN = {"title": "Иначе", "goal": "Другой подход", "agents": [{"role": "researcher", "goal": "разобраться", "count": 1}]}


async def fail(session, task_id, reason):
    from sqlalchemy import update

    await session.execute(update(Task).where(Task.id == uuid.UUID(task_id)).values(
        state="failed", result_outcome="failed", result={"summary": reason, "reason": "x", "limitations": []}))


async def failed_chain(sessionmaker, n):
    """Цепочка из n упавших попыток: каждая следующая — retry предыдущей."""
    async with transaction(sessionmaker) as s:
        snap = await tasks.create_task(s, goal="найти ключи", created_by=OWNER, role="finder")
        await fail(s, snap.task_id, "провал 1")
    last = snap
    for i in range(2, n + 1):
        async with transaction(sessionmaker) as s:
            last = await tasks.retry_task(s, last.task_id, expected_revision=(await tasks.get_task_snapshot(s, last.task_id)).revision)
            await fail(s, last.task_id, f"провал {i}")
    return last.task_id


async def test_two_failures_are_not_quarantined(sessionmaker):
    await failed_chain(sessionmaker, 2)
    async with transaction(sessionmaker) as s:
        assert await quarantine.sweep(s, None, OWNER) == {"quarantined": 0, "replanned": 0}


async def test_three_failures_are_quarantined_and_conductor_replans(sessionmaker):
    last = await failed_chain(sessionmaker, 3)
    seen = []

    async def chat(messages):
        seen.append(messages[-1]["content"])
        return json.dumps({"reply": "Попробуем иначе", "plan": PLAN})

    async with transaction(sessionmaker) as s:
        assert await quarantine.sweep(s, chat, OWNER) == {"quarantined": 1, "replanned": 1}
    assert "провал 1" in seen[0] and "провал 3" in seen[0]
    async with transaction(sessionmaker) as s:
        row = await s.scalar(select(TaskQuarantine))
        assert str(row.task_id) == last and row.status == "replanned" and row.failures == 3
        plan = await s.get(SwarmPlan, row.plan_id)
        assert plan.status == "proposed" and plan.session_id == row.session_id  # запуск — только решением владельца
        assert [m["author"] for m in await conductor.list_messages(s, row.session_id)] == ["system", "conductor"]
        assert (await tasks.get_task_snapshot(s, last)).state.value == "failed"
        assert await quarantine.sweep(s, chat, OWNER) == {"quarantined": 0, "replanned": 0}  # повторно не заводится


async def test_model_failure_keeps_the_entry_open_and_next_sweep_retries(sessionmaker):
    await failed_chain(sessionmaker, 3)

    async def broken(messages):
        raise RuntimeError("мост недоступен")

    async def good(messages):
        return json.dumps({"reply": "Какой вариант выберете?", "plan": None})

    async with transaction(sessionmaker) as s:
        assert await quarantine.sweep(s, broken, OWNER) == {"quarantined": 1, "replanned": 0}
    async with transaction(sessionmaker) as s:
        assert (await s.scalar(select(TaskQuarantine))).status == "open"
        assert await quarantine.sweep(s, good, OWNER) == {"quarantined": 0, "replanned": 1}
        assert (await s.scalar(select(TaskQuarantine))).plan_id is None  # вопрос владельцу вместо плана


async def test_http_sweep_list_dismiss_and_summary(sessionmaker):
    await failed_chain(sessionmaker, 3)

    async def chat(messages):
        return json.dumps({"reply": "ok", "plan": PLAN})

    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.state.conductor_chat = chat
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.post("/api/v1/royal/quarantine/sweep")).json() == {"quarantined": 1, "replanned": 1}
        items = (await c.get("/api/v1/royal/quarantine")).json()["items"]
        assert len(items) == 1 and items[0]["failures"] == 3
        assert (await c.get("/api/v1/royal/summary")).json()["quarantined"] == 1
        assert (await c.post(f"/api/v1/royal/quarantine/{items[0]['quarantine_id']}/dismiss")).json()["status"] == "dismissed"
        assert (await c.get("/api/v1/royal/quarantine")).json()["items"] == []


async def test_job_is_registered_only_with_a_conductor(sessionmaker):
    from swarmdeck.services import jobs

    assert "quarantine_sweep" not in jobs.build_registry(sessionmaker, OWNER)
    assert "quarantine_sweep" in jobs.build_registry(sessionmaker, OWNER, conductor_chat=lambda m: None)
