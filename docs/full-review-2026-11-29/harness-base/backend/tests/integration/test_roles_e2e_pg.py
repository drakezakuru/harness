"""Матрица ролей через HTTP: владелец/автор — полностью, чужой — статус, 403 на чужой live."""

import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.services import agent_events, decision_history
from swarmdeck.testing.factories import make_task

pytestmark = pytest.mark.pg
AUTHOR = uuid.UUID(int=9101)
OTHER = uuid.UUID(int=9102)


def client(sessionmaker, owner):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(owner))
    app.state.stream_poll = 0
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_roles_matrix_http(owner_engine, sessionmaker, monkeypatch):
    monkeypatch.setenv("SWARMDECK_AGENTS_ROLES_V1", "1")
    async with client(sessionmaker, AUTHOR) as a:
        project = (await a.post("/api/projects", json={"name": "P"})).json()
        pid = project["id"]
        sess = (await a.post(f"/api/projects/{pid}/sessions", json={"title": "секрет"})).json()
        assert (await a.patch(f"/api/projects/{pid}", json={"name": "P2"})).status_code == 200
        assert (await a.get(f"/api/projects/{pid}/settings")).status_code == 200
    async with owner_engine.begin() as conn:
        task = await make_task(conn, created_by=AUTHOR)
    async with sessionmaker.begin() as s:
        await agent_events.append(s, task_id=task, seq=1, kind="step", summary="live", project_id=uuid.UUID(pid))
        await decision_history.record(
            s, subject_kind="claim", subject_id=task, action="claim", actor_id=AUTHOR, project_id=uuid.UUID(pid), payload={"k": "v"},
        )
    async with client(sessionmaker, AUTHOR) as a:
        assert (await a.get(f"/api/agents/{task}/events")).status_code == 200
        rows = (await a.get("/api/history")).json()["items"]
        assert rows[0]["payload"] == {"k": "v"}
    async with client(sessionmaker, OTHER) as o:
        listed = (await o.get(f"/api/projects/{pid}/sessions")).json()["items"]
        assert [i["id"] for i in listed] == [sess["id"]] and listed[0]["title"] == "" and listed[0]["foreign"] is True
        assert (await o.patch(f"/api/projects/{pid}", json={"name": "x"})).status_code == 403
        assert (await o.delete(f"/api/projects/{pid}")).status_code == 403
        assert (await o.get(f"/api/projects/{pid}/settings")).status_code == 403
        assert (await o.put(f"/api/projects/{pid}/settings", json={"mask_enabled": False})).status_code == 403
        assert (await o.post(f"/api/projects/{pid}/sessions", json={"title": "t"})).status_code == 403
        assert (await o.patch(f"/api/sessions/{sess['id']}", json={"title": "x"})).status_code == 403
        assert (await o.get(f"/api/agents/{task}/events")).status_code == 403
        assert (await o.get(f"/api/agents/{task}/stream")).status_code == 403
        hist = (await o.get("/api/history")).json()["items"]
        assert hist[0]["payload"] == {} and hist[0]["foreign"] is True
        assert (await o.get(f"/api/agents/{uuid.uuid4()}/events")).status_code == 404


async def test_roles_flag_off_keeps_legacy(owner_engine, sessionmaker, monkeypatch):
    monkeypatch.setenv("SWARMDECK_AGENTS_ROLES_V1", "0")
    async with client(sessionmaker, AUTHOR) as a:
        pid = (await a.post("/api/projects", json={"name": "P"})).json()["id"]
    async with owner_engine.begin() as conn:
        task = await make_task(conn, created_by=AUTHOR)
    async with client(sessionmaker, OTHER) as o:
        assert (await o.patch(f"/api/projects/{pid}", json={"name": "x"})).status_code == 200
        assert (await o.get(f"/api/agents/{task}/events")).status_code == 404


async def _read_ids(response, count):
    ids = []
    async for line in response.aiter_lines():
        if line.startswith("id: "):
            ids.append(int(line[4:]))
            if len(ids) == count:
                break
    return ids


async def test_live_sse_drop_and_reconnect_over_a_real_socket(owner_engine, sessionmaker):
    import asyncio
    import socket

    import uvicorn

    async with owner_engine.begin() as conn:
        task = await make_task(conn, created_by=AUTHOR)
    async with sessionmaker.begin() as s:
        for i in range(1, 6):
            await agent_events.append(s, task_id=task, seq=i, kind="step", summary=f"s{i}")
    app = create_app(sessionmaker, FixedOwnerAuthenticator(AUTHOR))
    app.state.stream_poll = 0.05
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    try:
        # uvicorn.Server не публикует событие готовности: опрос флага — единственный способ
        while not server.started:  # noqa: ASYNC110
            await asyncio.sleep(0.05)
        url = f"http://127.0.0.1:{port}/api/agents/{task}/stream"
        async with httpx.AsyncClient(timeout=10) as http:
            async with http.stream("GET", url) as first:
                assert first.status_code == 200
                assert await _read_ids(first, 3) == [1, 2, 3]
            async with sessionmaker.begin() as s:
                for i in range(6, 8):
                    await agent_events.append(s, task_id=task, seq=i, kind="step", summary=f"s{i}")
            async with http.stream("GET", url, headers={"Last-Event-ID": "3"}) as second:
                assert await asyncio.wait_for(_read_ids(second, 4), 8) == [4, 5, 6, 7]
            async with http.stream("GET", url, headers={"Last-Event-ID": "7"}) as third:
                async def late():
                    await asyncio.sleep(0.3)
                    async with sessionmaker.begin() as s:
                        await agent_events.append(s, task_id=task, seq=8, kind="status", summary="late")
                writer = asyncio.create_task(late())
                got = await asyncio.wait_for(_read_ids(third, 1), 8)
                assert got == [8]
                await writer
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, 10)
