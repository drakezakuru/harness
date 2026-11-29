"""Проекты: CRUD, перевод сессий в «Без проекта» при удалении, архив."""

import uuid

import pytest
from sqlalchemy import text

from swarmdeck.core.db import transaction
from swarmdeck.services import projects
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=77)


async def test_crud_archive_and_orphaning(sessionmaker):
    async with transaction(sessionmaker) as session:
        legacy = uuid.uuid4()
        await session.execute(text("INSERT INTO chat_sessions (id, created_by) VALUES (:i, :a)"), {"i": legacy, "a": OWNER})
        project = await projects.create_project(session, name=" П1 ", author_id=OWNER)
        assert project["name"] == "П1" and project["archived_at"] is None
        pid = uuid.UUID(project["id"])
        created = await projects.create_session(session, pid, title="s", author_id=OWNER)
        assert [s["id"] for s in await projects.list_sessions(session, pid)] == [created["id"]]
        assert legacy.hex in {uuid.UUID(s["id"]).hex for s in await projects.list_sessions(session, None)}
        await projects.update_project(session, pid, name=None, archived=True)
        assert await projects.list_projects(session, include_archived=False) == []
        assert len(await projects.list_projects(session, include_archived=True)) == 1
        await projects.delete_project(session, pid)
        assert created["id"] in {s["id"] for s in await projects.list_sessions(session, None)}
        with pytest.raises(SwarmError) as err:
            await projects.get_project(session, pid)
        assert err.value.code == ErrorCode.not_found


async def test_settings_roundtrip_and_validation(sessionmaker):
    async with transaction(sessionmaker) as session:
        pid = uuid.UUID((await projects.create_project(session, name="П", author_id=OWNER))["id"])
        assert (await projects.get_settings(session, pid))["mask_enabled"] is False
        assert await projects.display_patterns(session, pid) == []
        saved = await projects.put_settings(
            session, pid, mask_enabled=True, mask_patterns=[r"sk-\w+"], workdir="/srv/p/", default_model="zb/sonnet-5.5", actor_id=OWNER,
        )
        assert saved["workdir"] == "/srv/p" and saved["mask_patterns"] == [r"sk-\w+"]
        assert await projects.display_patterns(session, pid) == [r"sk-\w+"]
        with pytest.raises(SwarmError):
            await projects.put_settings(session, pid, mask_enabled=True, mask_patterns=["("], workdir=None, default_model=None, actor_id=OWNER)
