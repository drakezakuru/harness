import uuid

import pytest
from sqlalchemy import text

from swarmdeck.services import events
from swarmdeck.testing.factories import make_attempt, make_operation, make_run, make_task

pytestmark = pytest.mark.pg


async def test_factories_build_a_consistent_chain(owner_engine):
    async with owner_engine.begin() as conn:
        root = await make_task(conn)
        child = await make_task(conn, parent_id=root, root_id=root, role="finder", source="spawn")
        run = await make_run(conn, root)
        op = await make_operation(conn, task_id=root, origin_run_id=run)
        attempt = await make_attempt(conn, op, run_id=run)
        scoped = await make_operation(conn, kind="registration", safety="nonrepeatable")
        unknown = await make_operation(conn, task_id=child, state="unknown")
        counts = (
            await conn.execute(
                text(
                    "SELECT (SELECT count(*) FROM tasks), (SELECT count(*) FROM agent_runs), "
                    "(SELECT count(*) FROM external_operations), (SELECT count(*) FROM operation_attempts)"
                )
            )
        ).one()
    assert counts == (2, 1, 3, 1)
    assert all(isinstance(i, uuid.UUID) for i in (root, child, run, op, attempt, scoped, unknown))


async def test_child_task_requires_parent_root(owner_engine):
    async with owner_engine.begin() as conn:
        root = await make_task(conn)
        with pytest.raises(ValueError):
            await make_task(conn, parent_id=root)


async def test_emit_is_not_implemented_by_default_and_recorder_replaces_it(recorded_events):
    event = events.DomainEvent(
        event_type="task.created",
        entity_type="task",
        entity_id=uuid.uuid4(),
        entity_revision=1,
        correlation_id=uuid.uuid4(),
    )
    event_id = await events.emit(None, event)
    assert recorded_events == [event] and isinstance(event_id, uuid.UUID)
