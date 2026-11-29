"""Создание дочерней задачи требует права `children.spawn` у самого запуска — и на HTTP-пути, не только в цикле агента."""

import uuid

import pytest
from sqlalchemy import text

from swarmdeck.services import tasks
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def spawn(sessionmaker, run):
    async with sessionmaker.begin() as session:
        snapshot = await tasks.get_task_snapshot(session, run.task_id)
        return await tasks.spawn_child(
            session, run.task_id, run_id=run.run_id, run_token=run.run_token, expected_revision=snapshot.revision,
            child_request_id=uuid.uuid4(), role="researcher", goal="проверить сайт",
        )


async def test_a_run_without_the_spawn_capability_cannot_create_children(sessionmaker):
    run = await start_run(sessionmaker, capabilities=("task.control", "artifact.read"))
    with pytest.raises(SwarmError) as refused:
        await spawn(sessionmaker, run)
    assert refused.value.code is ErrorCode.forbidden


async def test_a_run_with_the_capability_still_creates_a_child(sessionmaker):
    run = await start_run(sessionmaker, capabilities=("task.control", "children.spawn"))
    result = await spawn(sessionmaker, run)
    assert result.child_task.parent_task_id == run.task_id


async def test_the_tree_of_subtasks_is_bounded_by_children_per_task(sessionmaker):
    run = await start_run(sessionmaker, capabilities=("task.control", "children.spawn"))
    for _ in range(tasks.MAX_CHILDREN_PER_TASK):
        await spawn(sessionmaker, run)
    with pytest.raises(SwarmError) as refused:
        await spawn(sessionmaker, run)
    assert refused.value.code is ErrorCode.forbidden and "Лимит подзадач" in refused.value.message


async def test_a_recruiter_hands_out_at_most_six_children(sessionmaker):
    run = await start_run(sessionmaker, capabilities=("task.control", "children.spawn"))
    async with sessionmaker.begin() as session:
        await session.execute(text("UPDATE tasks SET role = 'recruiter' WHERE id = :i"), {"i": run.task_id})
    for _ in range(tasks.RECRUITER_MAX_CHILDREN):
        await spawn(sessionmaker, run)
    with pytest.raises(SwarmError) as refused:
        await spawn(sessionmaker, run)
    assert refused.value.code is ErrorCode.forbidden and "Лимит подзадач" in refused.value.message
    assert tasks.RECRUITER_MAX_CHILDREN == 6 and tasks.RECRUITER_MAX_DEPTH == 2


async def test_a_recruiter_cannot_spawn_another_recruiter(sessionmaker):
    run = await start_run(sessionmaker, capabilities=("task.control", "children.spawn"))
    async with sessionmaker.begin() as session:
        snapshot = await tasks.get_task_snapshot(session, run.task_id)
        with pytest.raises(SwarmError):
            await tasks.spawn_child(
                session, run.task_id, run_id=run.run_id, run_token=run.run_token, expected_revision=snapshot.revision,
                child_request_id=uuid.uuid4(), role="recruiter", goal="ещё рекрутер",
            )
