"""Список агентов на PostgreSQL: активные задачи, фильтр по проекту, терминальные скрыты."""

import json
import uuid

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import agent_list

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=77)


async def _task(session, state, params):
    task_id = uuid.uuid4()
    await session.execute(text(
        "INSERT INTO tasks (id, root_id, role, source, goal, created_by, state, params, result_outcome) "
        "VALUES (:i, :i, 'coder', 'owner', 'g', :o, :s, CAST(:p AS jsonb), CASE WHEN :s = 'done' THEN 'completed' END)"
    ), {"i": task_id, "o": OWNER, "s": state, "p": json.dumps(params)})
    return task_id


async def test_active_only_and_project_filter(sessionmaker):
    project = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        mine = await _task(session, "running", {"project_id": str(project), "model": "zb/x"})
        await _task(session, "running", {})
        await _task(session, "done", {"project_id": str(project)})
        everything = await agent_list.list_agents(session, group="role", project_id=None, default_ref="zb/d", registry_available=True)
        assert everything["total"] >= 2
        scoped = await agent_list.list_agents(session, group="role", project_id=project, default_ref="zb/d", registry_available=True)
        assert [i["task_id"] for g in scoped["groups"] for i in g["items"]] == [str(mine)]
        assert scoped["groups"][0]["items"][0]["upstream"]["model"] == "zb/x"
