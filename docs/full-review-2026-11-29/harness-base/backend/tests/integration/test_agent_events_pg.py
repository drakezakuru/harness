"""agent_events на PostgreSQL: seq, идемпотентность, докачка, 10k событий."""

import uuid

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import agent_events

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=77)


async def test_append_is_idempotent_and_readable_after_cursor(sessionmaker):
    task = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        await session.execute(text("INSERT INTO tasks (id, root_id, role, source, goal, created_by, state) VALUES (:i, :i, 'coder', 'owner', 'g', :o, 'running')"), {"i": task, "o": OWNER})
        assert await agent_events.next_seq(session, task) == 1
        assert await agent_events.append(session, task_id=task, seq=1, kind="step", summary="a") is True
        assert await agent_events.append(session, task_id=task, seq=1, kind="step", summary="dup") is False
        assert await agent_events.append(session, task_id=task, seq=2, kind="output", payload={"text": "x" * 100000}) is True
        assert await agent_events.next_seq(session, task) == 3
        rows = await agent_events.list_after(session, task, 1)
        assert [r.seq for r in rows] == [2] and len(rows[0].payload["text"]) == 100000


async def test_ten_thousand_events(sessionmaker):
    task = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        await session.execute(text("INSERT INTO tasks (id, root_id, role, source, goal, created_by, state) VALUES (:i, :i, 'coder', 'owner', 'g', :o, 'running')"), {"i": task, "o": OWNER})
        await session.execute(text(
            "INSERT INTO agent_events (id, task_id, seq, kind) SELECT gen_random_uuid(), :t, g, 'step' FROM generate_series(1, 10000) g"
        ), {"t": task})
        seen, cursor = 0, 0
        while rows := await agent_events.list_after(session, task, cursor):
            seen, cursor = seen + len(rows), rows[-1].seq
        assert seen == 10000
