"""B3: указания владельца работающему агенту: склейка в один блок, однократная выдача, отказ для завершённых задач (PostgreSQL)."""

import uuid

import httpx
import pytest
from sqlalchemy import update

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import Task
from swarmdeck.services import steering, tasks

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=79)


async def test_pending_steers_merge_into_one_block_and_are_given_once(sessionmaker):
    async with transaction(sessionmaker) as s:
        snap = await tasks.create_task(s, goal="искать", created_by=OWNER, role="finder")
    tid = uuid.UUID(snap.task_id)
    async with transaction(sessionmaker) as s:
        await steering.add(s, tid, "steer", "не ходи на форум")
        await steering.add(s, tid, "steer", "проверь Reddit")
        await steering.add(s, tid, "goal", "найти только бесплатные кредиты")
    async with transaction(sessionmaker) as s:
        note = await steering.take_pending(s, tid)
    assert note.startswith("[УКАЗАНИЯ ВЛАДЕЛЬЦА]") and note.count("[УКАЗАНИЯ ВЛАДЕЛЬЦА]") == 1
    assert note.index("не ходи на форум") < note.index("проверь Reddit") < note.index("НОВАЯ ЦЕЛЬ")
    async with transaction(sessionmaker) as s:
        assert await steering.take_pending(s, tid) is None
        assert [i["pending"] for i in await steering.list_for_task(s, tid)] == [False, False, False]  # история остаётся


async def test_http_validation_and_terminal_task(sessionmaker):
    async with transaction(sessionmaker) as s:
        snap = await tasks.create_task(s, goal="искать", created_by=OWNER, role="finder")
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        url = f"/api/v1/royal/tasks/{snap.task_id}/steer"
        assert (await c.post(url, json={"text": "  "})).status_code == 422
        assert (await c.post(url, json={"text": "x", "kind": "stop"})).status_code == 422
        assert (await c.post(f"/api/v1/royal/tasks/{uuid.uuid4()}/steer", json={"text": "x"})).status_code == 404
        assert (await c.post(url, json={"text": "ищи глубже"})).json()["pending"] is True
        assert [i["text"] for i in (await c.get(url)).json()["items"]] == ["ищи глубже"]
        async with transaction(sessionmaker) as s:
            await s.execute(update(Task).values(state="cancelled", result_outcome="cancelled"))
        assert (await c.post(url, json={"text": "поздно"})).status_code == 409
