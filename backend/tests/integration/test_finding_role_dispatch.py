"""Finding research uses the existing least-privileged loop, from queue through release."""

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select, text
from test_agent_runtime import j
from test_bot_delivery import drain, worker_for
from test_worker import Models, build, make_task, prepare, settle, state

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentRun, Task
from swarmdeck.services import capabilities, preemption, prompts, resources, tasks
from swarmdeck.services.runtime_roles import LOOP_ROLES, RUNTIME_ROLES_INFO
from swarmdeck.testing.telegram import Telegram

pytestmark = pytest.mark.pg


async def test_research_dispatch_preserves_role_bundle_caps_and_finishes_without_claim(sessionmaker, tmp_path, owner_sessionmaker):
    await prepare(sessionmaker)
    goal = "Read official offer terms and return a research summary"
    models = Models()
    models.gates[goal] = asyncio.Event()
    models.scripts[goal] = [j(action="fetch", url="https://acme.example/free"),
                           j(action="finish", outcome="partial", summary="Official terms checked; catalogue write unavailable", limitations=["No finding.draft capability"])]
    worker, actuator = build(sessionmaker, tmp_path, models, supported=LOOP_ROLES)
    task_id = await make_task(sessionmaker, goal, role="finding-researcher")
    observed = []
    original = actuator._port_factory

    def capture(started, task, bootstrap):
        observed.append(bootstrap)
        return original(started, task, bootstrap)

    actuator._port_factory = capture
    try:
        tick = await worker.tick()
        assert tick.leader and tick.started == 1
        for _ in range(50):
            snap = await state(sessionmaker, task_id)
            if snap.state.value == "running":
                break
            await asyncio.sleep(0.02)
        assert snap.state.value == "running" and snap.role.value == "finding-researcher"
        assert len(observed) == 1
        bootstrap = observed[0]
        assert bootstrap.role == "finding-researcher"
        assert set(bootstrap.capabilities) == set(capabilities.grant_for("finding-researcher"))
        async with transaction(sessionmaker) as session:
            run = await session.scalar(select(AgentRun).where(AgentRun.task_id == uuid.UUID(task_id)))
            assert run.prompt_bundle["prompt_bundle_id"] == bootstrap.prompt_bundle.bundle_id
            assert set(run.capabilities) == set(bootstrap.capabilities)
            role_prompt = await prompts.render_bundle(session, uuid.UUID(bootstrap.prompt_bundle.bundle_id))
            assert "finding-researcher" in role_prompt
        async with transaction(owner_sessionmaker) as session:
            before = (await session.execute(text("SELECT (SELECT count(*) FROM findings), (SELECT count(*) FROM offer_revisions), (SELECT count(*) FROM credentials)"))).one()
        models.gates[goal].set()
        await settle(worker)
        snap = await state(sessionmaker, task_id)
        assert snap.state.value == "done" and snap.result_outcome.value == "partial"
        assert models.calls == 2
        async with transaction(sessionmaker) as session:
            result = await tasks.get_task_result(session, task_id)
            assert "catalogue write unavailable" in result.summary
            assert await resources.list_leases(session) == []
        async with transaction(owner_sessionmaker) as session:
            after = (await session.execute(text("SELECT (SELECT count(*) FROM findings), (SELECT count(*) FROM offer_revisions), (SELECT count(*) FROM credentials)"))).one()
            assert before == after
    finally:
        models.gates[goal].set()
        await actuator.shutdown()


async def test_unsupported_role_is_reported_by_alert_and_delivery_without_reservation(sessionmaker, owner_sessionmaker):
    await prepare(sessionmaker)
    sessionmaker.configure(info={RUNTIME_ROLES_INFO: LOOP_ROLES})
    task_id = await make_task(sessionmaker, "Unsupported claim executor", role="finding-claimer")
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE tasks SET queued_at = now() - interval '3 hours' WHERE id = :id"), {"id": uuid.UUID(task_id)})
    async with transaction(sessionmaker) as session:
        # A PostgreSQL read-only transaction rejects reserve/flush and FOR UPDATE.
        await session.execute(text("SET TRANSACTION READ ONLY"))
        task = await session.get(Task, uuid.UUID(task_id))
        assert await preemption.queue_block_reason(session, task=task) == "unsupported_role"
        assert await resources.list_leases(session) == []
    # Prompt seeding emits >25 unrelated events; isolate the alert delivery under test.
    await drain(owner_sessionmaker)
    alerts = await preemption.alert_starving(sessionmaker, alert_after=timedelta(hours=2))
    assert alerts == [preemption.StarvationAlert(task_id, "unsupported_role")]
    telegram = Telegram()
    report = await worker_for(sessionmaker, telegram).tick()
    sent = telegram.sent("sendMessage")
    assert report.sent == 1 and len(sent) == 1
    assert "нет подключённого исполнителя" in sent[0]["text"]
    assert "впереди другие задачи" not in sent[0]["text"]
