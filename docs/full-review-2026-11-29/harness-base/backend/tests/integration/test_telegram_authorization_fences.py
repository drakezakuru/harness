"""Действие Telegram разрешено только живому запуску с назначением: каждое условие по отдельности закрывает доступ."""

import uuid

import pytest
from sqlalchemy import text
from test_telegram_assignments import running_task
from test_telegram_integration import OWNER, fixture_route

from swarmdeck.core.db import transaction
from swarmdeck.services import telegram as svc
from swarmdeck.wire import telegram as dto
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class World:
    def __init__(self, bot, target, task_id, run_id, assignment):
        self.bot, self.target, self.task_id, self.run_id, self.assignment = bot, target, task_id, run_id, assignment

    async def authorize(self, sessionmaker, *, owner=OWNER, action="draft", target=None, run_id=None, task_id=None, bot=None):
        async with transaction(sessionmaker) as session:
            return await svc.authorize_task(
                session, owner, task_id or self.task_id, bot or self.bot.id, target or self.target.id, action, run_id=run_id or self.run_id,
            )


@pytest.fixture
async def world(sessionmaker):
    bot, target = await fixture_route(sessionmaker)
    task_id, run_id = await running_task(sessionmaker)
    async with transaction(sessionmaker) as session:
        assignment = await svc.assign(session, OWNER, dto.AssignmentInput(task_id=task_id, bot_id=bot.id, targets=[target.id], actions=["draft"]))
    return World(bot, target, task_id, run_id, assignment)


async def denied(awaitable, *codes):
    with pytest.raises(SwarmError) as info:
        await awaitable
    if codes:
        assert info.value.code in codes
    return info.value.code


async def test_the_baseline_is_allowed(world, sessionmaker):
    assert (await world.authorize(sessionmaker)).id == world.assignment.id


BREAKS = {
    "dispatch_not_ready": "UPDATE system_control SET dispatch_ready = false",
    "leader_lease_expired": "UPDATE leader_leases SET expires_at = now() - interval '1 minute'",
    "leader_epoch_changed": "UPDATE leader_leases SET leader_epoch = leader_epoch + 1",
    "leader_holder_changed": f"UPDATE leader_leases SET holder_id = '{uuid.UUID(int=77)}'",
    "run_not_running": "UPDATE agent_runs SET status = 'finished'",
    "run_expired": "UPDATE agent_runs SET expires_at = now() - interval '1 minute'",
    "run_epoch_changed": "UPDATE tasks SET run_epoch = run_epoch + 1",
}


@pytest.mark.parametrize("name", sorted(BREAKS))
async def test_each_broken_run_condition_fails_closed(world, sessionmaker, owner_sessionmaker, name):
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text(BREAKS[name]))
    await denied(world.authorize(sessionmaker), ErrorCode.stale_run, ErrorCode.forbidden, ErrorCode.system_paused, ErrorCode.state_conflict)


async def test_a_finished_task_state_closes_access_through_the_task_check(world, sessionmaker):
    from swarmdeck.services import tasks

    async with transaction(sessionmaker) as session:
        current = await tasks.get_task_snapshot(session, world.task_id)
        await tasks.cancel_task(session, world.task_id, expected_revision=current.revision)
    await denied(world.authorize(sessionmaker), ErrorCode.stale_run)


async def test_a_run_id_of_another_run_is_refused(world, sessionmaker):
    await denied(world.authorize(sessionmaker, run_id=uuid.uuid4()), ErrorCode.stale_run, ErrorCode.forbidden)


async def test_another_owner_another_bot_another_target_and_another_action_are_refused(world, sessionmaker):
    await denied(world.authorize(sessionmaker, owner=uuid.UUID(int=999)), ErrorCode.stale_run)
    await denied(world.authorize(sessionmaker, bot=uuid.uuid4()))
    await denied(world.authorize(sessionmaker, target=uuid.uuid4()))
    for action in ("media", "publish", "chat", "forward"):
        await denied(world.authorize(sessionmaker, action=action))
    await denied(world.authorize(sessionmaker, task_id=uuid.uuid4()), ErrorCode.stale_run)


async def test_a_second_assignment_for_other_actions_does_not_widen_the_first(world, sessionmaker):
    async with transaction(sessionmaker) as session:
        await svc.assign(session, OWNER, dto.AssignmentInput(task_id=world.task_id, bot_id=world.bot.id, targets=[world.target.id], actions=["media"]))
    assert (await world.authorize(sessionmaker, action="media")).actions == ["media"]
    assert (await world.authorize(sessionmaker, action="draft")).id == world.assignment.id
    await denied(world.authorize(sessionmaker, action="publish"))


async def test_assign_refuses_foreign_tasks_non_bot_parents_and_targets_of_another_bot(world, sessionmaker):
    other_bot, other_target = await fixture_route(sessionmaker)

    async def assign(**over):
        fields = {"task_id": world.task_id, "bot_id": world.bot.id, "targets": [world.target.id], "actions": ["draft"], **over}
        async with transaction(sessionmaker) as session:
            await svc.assign(session, OWNER, dto.AssignmentInput(**fields))

    await denied(assign(task_id=uuid.uuid4()), ErrorCode.not_found)
    await denied(assign(bot_id=world.target.id), ErrorCode.validation_error)  # назначать можно только бота или аккаунт
    await denied(assign(targets=[other_target.id]), ErrorCode.validation_error)  # цель другого бота
    await denied(assign(targets=[uuid.uuid4()]), ErrorCode.not_found)
    await assign()  # корректное назначение по-прежнему проходит
