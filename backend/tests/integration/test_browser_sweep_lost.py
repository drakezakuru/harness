# ruff: noqa: F811
"""BrowserService: закрытие просроченных сессий и пометка потерянного рендерера (в рабочем коде вызова sweep пока нет — см. docs/РЕШЕНИЯ-ДЖЕВА.md)."""

import uuid

import pytest
from sqlalchemy import select, text
from test_browser_lifecycle import _recorded, browser_client, open_interactive  # noqa: F401

from swarmdeck.core.db import transaction
from swarmdeck.core.models.browser import BrowserSessionRow
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg


async def setup(sessionmaker, browser_client, count=1):
    run = await start_run(sessionmaker, capabilities=("browser.read", "browser.act"))
    client, renderer, service = browser_client(run.owner_id)
    headers = {"Authorization": f"Bearer {run.run_token}"}
    leases = []
    async with client:
        for index in range(count):
            leases.append(await open_interactive(client, headers, purpose=f"s{index}"))
    return renderer, service, [uuid.UUID(lease["session_id"]) for lease in leases]


async def session_state(sessionmaker, session_id):
    async with transaction(sessionmaker) as db:
        row = await db.get(BrowserSessionRow, session_id)
        return row.state, row.renderer_handle


async def expire(owner_sessionmaker, *session_ids):
    async with transaction(owner_sessionmaker) as db:
        for session_id in session_ids:
            await db.execute(text("UPDATE browser_sessions SET expires_at = now() - interval '1 minute' WHERE session_id = :id"), {"id": session_id})


async def test_sweep_closes_an_expired_session_and_releases_its_context_once(sessionmaker, owner_sessionmaker, browser_client):
    renderer, service, (session_id,) = await setup(sessionmaker, browser_client)
    assert await service.sweep_expired() == 0 and (await session_state(sessionmaker, session_id))[0] == "active_agent"
    await expire(owner_sessionmaker, session_id)
    assert await service.sweep_expired() == 1
    assert (await session_state(sessionmaker, session_id)) == ("closed", None)
    assert renderer.calls.count("close_context") == 1 and renderer.handles == {}
    assert await service.sweep_expired() == 0 and renderer.calls.count("close_context") == 1


async def test_a_renderer_failure_while_closing_keeps_the_handle_and_reports_not_closed(sessionmaker, owner_sessionmaker, browser_client):
    renderer, service, (session_id,) = await setup(sessionmaker, browser_client)
    await expire(owner_sessionmaker, session_id)

    async def broken(handle):
        raise RuntimeError("рендерер недоступен")

    original = renderer.close_context
    renderer.close_context = broken
    assert await service.sweep_expired() == 0
    state, handle = await session_state(sessionmaker, session_id)
    assert state == "closing" and handle is not None  # контекст ещё не закрыт — handle сохранён для повтора
    renderer.close_context = original
    assert await service._close_internal(session_id) is True  # прямое повторное закрытие доводит дело до конца
    assert (await session_state(sessionmaker, session_id)) == ("closed", None) and renderer.handles == {}


async def test_closing_a_missing_or_already_closed_session_reports_false(sessionmaker, owner_sessionmaker, browser_client):
    renderer, service, (session_id,) = await setup(sessionmaker, browser_client)
    assert await service._close_internal(uuid.uuid4()) is False
    assert await service._close_internal(session_id) is True
    assert await service._close_internal(session_id) is False
    assert renderer.calls.count("close_context") == 1


async def test_renderer_lost_marks_the_session_lost_once_and_says_so(sessionmaker, browser_client):
    renderer, service, (session_id,) = await setup(sessionmaker, browser_client)
    observation = await service.mark_renderer_lost(session_id)
    assert "renderer_lost" in observation.limitations
    assert (await session_state(sessionmaker, session_id))[0] == "lost"
    async with transaction(sessionmaker) as db:
        revision = (await db.scalar(select(BrowserSessionRow.revision).where(BrowserSessionRow.session_id == session_id)))
    again = await service.mark_renderer_lost(session_id)  # повтор безвреден: ревизия не растёт
    assert "renderer_lost" in again.limitations
    async with transaction(sessionmaker) as db:
        assert (await db.scalar(select(BrowserSessionRow.revision).where(BrowserSessionRow.session_id == session_id))) == revision


async def test_renderer_lost_for_an_unknown_session_is_not_found(sessionmaker, browser_client):
    _, service, _ = await setup(sessionmaker, browser_client)
    with pytest.raises(SwarmError) as info:
        await service.mark_renderer_lost(uuid.uuid4())
    assert info.value.code == ErrorCode.not_found


async def test_a_lost_session_can_still_be_closed(sessionmaker, browser_client):
    renderer, service, (session_id,) = await setup(sessionmaker, browser_client)
    await service.mark_renderer_lost(session_id)
    assert await service._close_internal(session_id) is True
    assert (await session_state(sessionmaker, session_id)) == ("closed", None)
