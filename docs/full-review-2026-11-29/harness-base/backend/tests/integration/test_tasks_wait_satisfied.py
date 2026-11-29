"""Родитель ждёт детей: возвращается в очередь только когда завершён последний из них (все терминальные исходы считаются)."""

import uuid

import pytest
from test_tasks_lifecycle import _create_task, _prepare_dispatch, _start

from swarmdeck.services import leases, tasks
from swarmdeck.testing.hosts import ROOMY_CAPS, ROOMY_FREE, prepare_host

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


async def parent_with_children(session, holder, count):
    await _prepare_dispatch(session, holder)
    await prepare_host(session, caps=ROOMY_CAPS, metrics=ROOMY_FREE)
    parent = await _create_task(session)
    parent_run = await _start(session, parent.task_id, parent.revision, holder)
    await leases.heartbeat(session, parent_run.run_token)
    revision = (await tasks.get_task_snapshot(session, parent.task_id)).revision
    children, runs = [], []
    for index in range(count):
        spawned = await tasks.spawn_child(
            session, parent.task_id, run_id=parent_run.run_id, run_token=parent_run.run_token, expected_revision=revision,
            child_request_id=uuid.uuid4(), role="finder", goal=f"Искать данные {index}",
        )
        revision = spawned.parent_revision
        children.append(spawned.child_task)
    for child in children:
        run = await _start(session, child.task_id, child.revision, holder)
        await leases.heartbeat(session, run.run_token)
        runs.append(run)
    waiting = await tasks.wait_for_children(
        session, parent.task_id, run_id=parent_run.run_id, run_token=parent_run.run_token, expected_revision=revision,
        child_task_ids=[child.task_id for child in children], completion_policy="all_terminal", checkpoint_artifact_id=uuid.uuid4(),
    )
    return parent, waiting, children, runs


async def finish(session, child, run, outcome="completed"):
    current = await tasks.get_task_snapshot(session, child.task_id)
    if outcome == "failed":
        return await tasks.fail_task(session, child.task_id, expected_revision=current.revision, reason="timeout")
    return await tasks.finish_task(session, child.task_id, run_id=run.run_id, run_token=run.run_token, expected_revision=current.revision, outcome=outcome, summary="готово")


async def test_parent_stays_waiting_until_the_last_child_is_terminal_then_is_queued_once(sessionmaker):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        parent, waiting, children, runs = await parent_with_children(session, holder, 2)
        assert waiting.state == "waiting" and not waiting.wait.satisfied
        await finish(session, children[0], runs[0])
        middle = await tasks.get_task_snapshot(session, parent.task_id)
        assert middle.state == "waiting" and not middle.wait.satisfied  # один ребёнок ещё жив
        await finish(session, children[1], runs[1])
        done = await tasks.get_task_snapshot(session, parent.task_id)
        assert done.state == "queued" and done.wait.satisfied
        assert int(done.revision) > int(middle.revision)


async def test_a_failed_child_also_releases_the_parent(sessionmaker):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        parent, _, children, runs = await parent_with_children(session, holder, 1)
        await finish(session, children[0], runs[0], outcome="failed")
        done = await tasks.get_task_snapshot(session, parent.task_id)
        assert done.state == "queued" and done.wait.satisfied


async def test_a_cancelled_child_releases_the_parent_too(sessionmaker):
    holder = uuid.uuid4()
    async with sessionmaker() as session, session.begin():
        parent, _, children, _ = await parent_with_children(session, holder, 1)
        current = await tasks.get_task_snapshot(session, children[0].task_id)
        await tasks.cancel_task(session, children[0].task_id, expected_revision=current.revision)
        done = await tasks.get_task_snapshot(session, parent.task_id)
        assert done.state == "queued" and done.wait.satisfied
