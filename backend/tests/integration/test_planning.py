"""RolePlanner: роль → bundle и права; resume с pin; нет промпта — нет запуска (PostgreSQL, подставной actuator)."""

import uuid

import pytest
from sqlalchemy import text
from test_orchestrator import FakeActuator, boot, enqueue, leader

from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import AgentRun
from swarmdeck.serve import ADAPTER_DIGEST
from swarmdeck.services import leases, orchestrator, prompts, tasks
from swarmdeck.services.planning import RolePlanner
from swarmdeck.testing.factories import digest

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=62)
ADAPTER = digest("loop-adapter")


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def set_task(owner_sessionmaker, task_id, **columns):
    sets = ", ".join(f"{name} = :{name}" for name in columns)
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text(f"UPDATE tasks SET {sets} WHERE id = :id"), {"id": uuid.UUID(task_id), **columns})


async def candidate(sessionmaker, task_id):
    async with transaction(sessionmaker) as session:
        return next(c for c in await orchestrator.list_candidates(session) if c.task_id == task_id)


async def test_without_published_prompts_nothing_starts_and_with_them_the_role_gets_bundle_and_rights(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    _, lead = await leader(sessionmaker)
    (task,) = await enqueue(sessionmaker, owner_sessionmaker, (1, 0))
    await set_task(owner_sessionmaker, task, role="coder")
    planner = RolePlanner(sessionmaker, adapter_digest=ADAPTER)
    assert await planner.plan(await candidate(sessionmaker, task)) is None  # промпт не опубликован

    async with transaction(sessionmaker) as session:
        await prompts.seed_defaults(session, author_id=OWNER)
    spec = await planner.plan(await candidate(sessionmaker, task))
    assert spec is not None and spec.adapter_digest == ADAPTER and "sandbox.exec" in spec.capabilities
    assert "llm.paid" not in spec.capabilities and "tools.fetch" not in spec.capabilities
    async with transaction(sessionmaker) as session:
        text_ = await prompts.render_bundle(session, spec.prompt_bundle_id)
    assert "кодер" in text_ and "swarmdeck" in text_

    actuator = FakeActuator(sessionmaker)
    report = await orchestrator.dispatch_cycle(sessionmaker, lead, planner, actuator)
    assert actuator.launched == [task] and len(report.started) == 1


async def test_fresh_loop_dispatch_persists_current_adapter_identity(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    _, lead = await leader(sessionmaker)
    async with transaction(sessionmaker) as session:
        await prompts.seed_defaults(session, author_id=OWNER)
    (task,) = await enqueue(sessionmaker, owner_sessionmaker, (1, 0))
    planner = RolePlanner(sessionmaker, adapter_digest=ADAPTER_DIGEST)
    actuator = FakeActuator(sessionmaker)
    report = await orchestrator.dispatch_cycle(sessionmaker, lead, planner, actuator)
    assert actuator.launched == [task]
    (started,) = report.started
    async with transaction(sessionmaker) as session:
        run = await session.get(AgentRun, uuid.UUID(started.run_id))
        assert run.adapter["digest"] == ADAPTER_DIGEST


async def test_important_hint_ceiling_and_unsupported_roles(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    await leader(sessionmaker)
    async with transaction(sessionmaker) as session:
        await prompts.seed_defaults(session, author_id=OWNER)
    important, child, claim = await enqueue(sessionmaker, owner_sessionmaker, (1, 0), (1, 0), (1, 0))
    await set_task(owner_sessionmaker, important, role="finder", important=True)
    await set_task(owner_sessionmaker, claim, role="claim")
    async with transaction(owner_sessionmaker) as session:
        await session.execute(
            text("UPDATE tasks SET role = 'browser', params = CAST(:p AS jsonb) WHERE id = :id"),
            {"p": '{"capability_ceiling": ["task.control", "llm.free"]}', "id": uuid.UUID(child)},
        )
    planner = RolePlanner(sessionmaker, adapter_digest=ADAPTER)
    spec = await planner.plan(await candidate(sessionmaker, important))
    assert spec is not None and "llm.paid" in spec.capabilities and "finding.draft" in spec.capabilities
    limited = await planner.plan(await candidate(sessionmaker, child))
    assert limited is not None and set(limited.capabilities) == {"task.control", "llm.free"}
    assert await planner.plan(await candidate(sessionmaker, claim)) is None  # claim — не через общий планировщик


async def test_a_resumed_task_keeps_its_pinned_prompts_and_adapter(sessionmaker, owner_sessionmaker):
    await boot(sessionmaker)
    _, lead = await leader(sessionmaker)
    async with transaction(sessionmaker) as session:
        await prompts.seed_defaults(session, author_id=OWNER)
    (task,) = await enqueue(sessionmaker, owner_sessionmaker, (1, 0))
    planner = RolePlanner(sessionmaker, adapter_digest=ADAPTER)
    report = await orchestrator.dispatch_cycle(sessionmaker, lead, planner, FakeActuator(sessionmaker))
    (run,) = report.started
    async with transaction(sessionmaker) as session:
        snap = await tasks.get_task_snapshot(session, task)
        await leases.record_checkpoint(session, run_id=run.run_id, run_token=run.run_token, expected_revision=snap.revision)
        old = await prompts.resolve_bundle(session, role="researcher")
        pointer = await prompts.current(session, kind="role", name="researcher")
    async with transaction(sessionmaker) as session:
        await prompts.publish(session, kind="role", name="researcher", content="Совсем новая роль", author_id=OWNER, expected_revision=pointer.revision)
    async with transaction(sessionmaker) as session:  # исполнитель пропал: запуск потерян, задача снова в очереди
        snap = await tasks.get_task_snapshot(session, task)
        await leases.recover_lost_run(session, run.run_id, expected_revision=snap.revision)
        # Перевыдача после потери аренды идёт с паузой backoff; тест про привязку промптов, а не про паузу.
        await session.execute(text("UPDATE tasks SET retry_after = now() - interval '1 second' WHERE id = :t"), {"t": task})
    spec = await planner.plan(await candidate(sessionmaker, task))
    assert spec is not None and str(spec.prompt_bundle_id) == old.bundle_id  # прежний bundle, а не «самая новая» версия
    (other,) = await enqueue(sessionmaker, owner_sessionmaker, (1, 0))
    fresh = await planner.plan(await candidate(sessionmaker, other))
    assert fresh is not None and str(fresh.prompt_bundle_id) != old.bundle_id


async def test_browser_act_follows_the_task_source_not_the_role(sessionmaker, owner_sessionmaker):
    """F-07 (ревью 2026-10-17): обычная browser-задача — только read; claim-конвейер помечает свои задачи — они с act."""
    import json as _json

    await boot(sessionmaker)
    await leader(sessionmaker)
    async with transaction(sessionmaker) as session:
        await prompts.seed_defaults(session, author_id=OWNER)
    plain, claim, flagged, spawned = await enqueue(sessionmaker, owner_sessionmaker, (1, 0), (1, 0), (1, 0), (1, 0))
    for task in (plain, claim, flagged, spawned):
        await set_task(owner_sessionmaker, task, role="browser")
    await set_task(owner_sessionmaker, claim, params=_json.dumps({"claim_finding_id": str(uuid.uuid4())}))
    await set_task(owner_sessionmaker, flagged, params=_json.dumps({"allow_browser_act": True}))
    # spawn-ребёнок: params — только потолок родителя, пометок доверия у него не бывает
    await set_task(owner_sessionmaker, spawned, params=_json.dumps({"capability_ceiling": [
        "task.control", "artifact.read", "artifact.write", "journal.read", "llm.free",
        "tools.search", "tools.fetch", "browser.read", "browser.act",
    ]}))
    planner = RolePlanner(sessionmaker, adapter_digest=ADAPTER)

    spec_plain = await planner.plan(await candidate(sessionmaker, plain))
    assert spec_plain is not None and "browser.read" in spec_plain.capabilities
    assert "browser.act" not in spec_plain.capabilities

    for trusted in (claim, flagged):
        spec = await planner.plan(await candidate(sessionmaker, trusted))
        assert spec is not None and "browser.act" in spec.capabilities

    spec_spawned = await planner.plan(await candidate(sessionmaker, spawned))
    assert spec_spawned is not None and "browser.act" not in spec_spawned.capabilities  # потолок-то есть, а доверия нет
