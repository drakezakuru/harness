"""Выбранная сессия (шаг 2b): бот пишет, панель читает, чужая сессия — 404."""

import uuid

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.royal import ChatSession

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=101)
OTHER = uuid.UUID(int=202)


@pytest.fixture
async def client(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def _session(sessionmaker, owner=OWNER) -> uuid.UUID:
    sid = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        session.add(ChatSession(id=sid, created_by=owner, title="Сессия"))
    return sid


async def test_get_defaults_to_null(client):
    assert (await client.get("/api/owner/current-session")).json() == {
        "schema_version": "0.2", "session_id": None,
    }


async def test_set_get_and_clear(client, sessionmaker):
    sid = await _session(sessionmaker)
    saved = await client.put("/api/owner/current-session", json={"session_id": str(sid)})
    assert saved.status_code == 200, saved.text
    assert saved.json()["session_id"] == str(sid)
    assert (await client.get("/api/owner/current-session")).json()["session_id"] == str(sid)

    # повторный выбор другой сессии перезаписывает строку-синглтон
    second = await _session(sessionmaker)
    await client.put("/api/owner/current-session", json={"session_id": str(second)})
    assert (await client.get("/api/owner/current-session")).json()["session_id"] == str(second)

    cleared = await client.put("/api/owner/current-session", json={"session_id": None})
    assert cleared.json()["session_id"] is None
    assert (await client.get("/api/owner/current-session")).json()["session_id"] is None


async def test_foreign_and_missing_session_is_404(client, sessionmaker):
    foreign = await _session(sessionmaker, owner=OTHER)
    assert (await client.put("/api/owner/current-session", json={"session_id": str(foreign)})).status_code == 404
    assert (await client.put("/api/owner/current-session", json={"session_id": str(uuid.uuid4())})).status_code == 404
    # неудачная запись не должна затирать прежний выбор
    sid = await _session(sessionmaker)
    await client.put("/api/owner/current-session", json={"session_id": str(sid)})
    await client.put("/api/owner/current-session", json={"session_id": str(foreign)})
    assert (await client.get("/api/owner/current-session")).json()["session_id"] == str(sid)


async def test_deleted_session_clears_the_link(client, sessionmaker, owner_engine):
    sid = await _session(sessionmaker)
    await client.put("/api/owner/current-session", json={"session_id": str(sid)})
    # удаление — суперпользователем: у runtime-роли на chat_sessions только чтение/запись
    sm = async_sessionmaker(owner_engine, expire_on_commit=False)
    async with transaction(sm) as session:
        await session.delete(await session.get(ChatSession, sid))
    assert (await client.get("/api/owner/current-session")).json()["session_id"] is None


async def test_bad_body_is_validation_error(client):
    assert (await client.put("/api/owner/current-session", json={"session_id": "не-uuid"})).status_code == 422
    assert (await client.put("/api/owner/current-session", json={"bogus": 1})).status_code == 422
