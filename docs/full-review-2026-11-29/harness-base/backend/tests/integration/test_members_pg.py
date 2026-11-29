"""Приглашения и вход не-владельцев: владелец/автор приглашает, приглашённый пишет и видит без маски, наблюдатель читает с маской."""

import asyncio
import uuid
from contextlib import aclosing

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.owner_login import CookieSessionAuthenticator
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.models.royal import SwarmPlan
from swarmdeck.services import agent_events, decision_history
from swarmdeck.services.members import MemberSessions
from swarmdeck.services.owner_sessions import OwnerSessions
from swarmdeck.testing.factories import make_task

pytestmark = pytest.mark.pg
AUTHOR = uuid.UUID(int=9201)
STRANGER = uuid.UUID(int=9202)
KEY = b"k" * 32
SECRET = "sk-live-1234567890"


def owner_client(sessionmaker, owner):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(owner), member_sessions=MemberSessions(sessionmaker, csrf_key=KEY))
    app.state.stream_poll = 0
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://t")


def member_client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://t")


@pytest.fixture
async def world(owner_engine, sessionmaker):
    async with owner_client(sessionmaker, AUTHOR) as a:
        pid = (await a.post("/api/projects", json={"name": "P"})).json()["id"]
        await a.put(f"/api/projects/{pid}/settings", json={"mask_enabled": True, "mask_patterns": ["sk-live-[0-9]+"]})
        sid = (await a.post(f"/api/projects/{pid}/sessions", json={"title": "рабочая"})).json()["id"]
    async with owner_engine.begin() as conn:
        task = await make_task(conn, created_by=AUTHOR)
        await conn.execute(text("INSERT INTO chat_messages (id, session_id, author, content) VALUES (:i, :s, 'owner', :c)"),
                           {"i": uuid.uuid4(), "s": uuid.UUID(sid), "c": f"ключ {SECRET}"})
    async with sessionmaker.begin() as s:
        s.add(SwarmPlan(id=uuid.uuid4(), session_id=uuid.UUID(sid), created_by=AUTHOR, plan={}, estimated_agents=1,
                        estimated_cost_usd=0, estimated_minutes=1, root_task_id=task))
        await agent_events.append(s, task_id=task, seq=1, kind="step", summary=f"вывод {SECRET}", project_id=uuid.UUID(pid))
        await decision_history.record(s, subject_kind="claim", subject_id=task, action="claim", actor_id=AUTHOR,
                                      project_id=uuid.UUID(pid), payload={"k": SECRET})
    return pid, sid, task


async def _accept(app, token, login):
    m = member_client(app)
    r = await m.post("/api/member/accept", json={"token": token, "login": login, "password": "correct-horse"})
    assert r.status_code == 201, r.text
    m.headers["x-csrf-token"] = r.json()["csrf_token"]
    return m, r.json()


async def test_invited_member_and_observer_flow(world, sessionmaker, monkeypatch):
    monkeypatch.setenv("SWARMDECK_AGENTS_ROLES_V1", "1")
    pid, sid, task = world
    app = create_app(sessionmaker, FixedOwnerAuthenticator(AUTHOR), member_sessions=MemberSessions(sessionmaker, csrf_key=KEY))
    app.state.stream_poll = 0
    async with member_client(app) as a:
        inv = (await a.post(f"/api/sessions/{sid}/invitations")).json()
        obs = (await a.post("/api/members/observer-invitations")).json()
    assert inv["access"] == "write" and obs["access"] == "observe"

    guest, _ = await _accept(app, inv["token"], "guest")
    async with aclosing(guest):
        me = (await guest.get("/api/member/me")).json()
        assert me["observer"] is False
        assert [s["id"] for s in (await guest.get("/api/member/sessions")).json()["items"]] == [sid]
        msgs = (await guest.get(f"/api/member/sessions/{sid}/messages")).json()["items"]
        assert SECRET in msgs[0]["content"]
        assert (await guest.post(f"/api/member/sessions/{sid}/messages", json={"text": "привет"})).status_code == 201
        events = (await guest.get(f"/api/member/agents/{task}/events")).json()["items"]
        assert SECRET in events[0]["summary"]
        assert [t["task_id"] for t in (await guest.get(f"/api/member/sessions/{sid}/tasks")).json()["items"]] == [str(task)]
        hist = (await guest.get("/api/member/history")).json()["items"]
        assert hist[0]["payload"] == {"k": SECRET}
        assert (await guest.post("/api/member/sessions/" + str(uuid.uuid4()) + "/messages", json={"text": "x"})).status_code == 403
        assert (await guest.post(f"/api/member/sessions/{sid}/messages", json={"text": "x"}, headers={"x-csrf-token": "bad"})).status_code == 403

    watcher, _ = await _accept(app, obs["token"], "watcher")
    async with aclosing(watcher):
        assert (await watcher.get("/api/member/me")).json()["observer"] is True
        assert [s["id"] for s in (await watcher.get("/api/member/sessions")).json()["items"]] == [sid]
        msgs = (await watcher.get(f"/api/member/sessions/{sid}/messages")).json()["items"]
        assert SECRET not in str(msgs) and "ключ" in msgs[0]["content"]
        events = (await watcher.get(f"/api/member/agents/{task}/events")).json()["items"]
        assert SECRET not in str(events)
        assert SECRET not in str((await watcher.get("/api/member/history")).json())
        assert (await watcher.post(f"/api/member/sessions/{sid}/messages", json={"text": "x"})).status_code == 403

    async with owner_client(sessionmaker, STRANGER) as other:
        assert (await other.post(f"/api/sessions/{sid}/invitations")).status_code == 403
        assert (await other.get(f"/api/sessions/{sid}/members")).status_code == 403
        assert (await other.delete(f"/api/sessions/{sid}/members/{me['member_id']}")).status_code == 403


async def test_reuse_expired_and_wrong_password(world, sessionmaker, owner_engine):
    _, sid, _ = world
    app = create_app(sessionmaker, FixedOwnerAuthenticator(AUTHOR), member_sessions=MemberSessions(sessionmaker, csrf_key=KEY))
    async with member_client(app) as a:
        inv = (await a.post(f"/api/sessions/{sid}/invitations")).json()
        revoked = (await a.post(f"/api/sessions/{sid}/invitations")).json()
        assert (await a.delete(f"/api/sessions/{sid}/invitations/{revoked['id']}")).status_code == 204
        expired = (await a.post(f"/api/sessions/{sid}/invitations")).json()
    async with owner_engine.begin() as conn:
        await conn.execute(text("UPDATE member_invitations SET expires_at = now() - interval '1 second' WHERE id = :i"), {"i": uuid.UUID(expired["id"])})
    await _accept(app, inv["token"], "once")
    async with member_client(app) as m:
        for token in (inv["token"], revoked["token"], expired["token"]):
            r = await m.post("/api/member/accept", json={"token": token, "login": "twice", "password": "correct-horse"})
            assert r.status_code == 404
        assert (await m.post("/api/member/accept", json={"token": "x", "login": "a", "password": "short"})).status_code == 422
        assert (await m.post("/api/member/login", json={"login": "once", "password": "wrong-password"})).status_code == 401
        assert (await m.post("/api/member/login", json={"login": "nobody", "password": "wrong-password"})).status_code == 401
        assert (await m.get("/api/member/me")).status_code == 401
        good = await m.post("/api/member/login", json={"login": "once", "password": "correct-horse"})
        assert good.status_code == 200 and (await m.get("/api/member/me")).status_code == 200
        out = await m.post("/api/member/logout", headers={"x-csrf-token": good.json()["csrf_token"]})
        assert out.status_code == 204
        assert (await m.get("/api/member/me")).status_code == 401


async def test_login_blocks_after_five_failures(world, sessionmaker):
    _, sid, _ = world
    app = create_app(sessionmaker, FixedOwnerAuthenticator(AUTHOR), member_sessions=MemberSessions(sessionmaker, csrf_key=KEY))
    async with member_client(app) as a:
        inv = (await a.post(f"/api/sessions/{sid}/invitations")).json()
    await _accept(app, inv["token"], "locked")
    async with member_client(app) as m:
        for _ in range(5):
            assert (await m.post("/api/member/login", json={"login": "locked", "password": "wrong-password"})).status_code == 401
        assert (await m.post("/api/member/login", json={"login": "locked", "password": "correct-horse"})).status_code == 429


async def test_revoke_stops_login_and_live_stream(world, sessionmaker):
    import socket

    import uvicorn

    pid, sid, task = world
    app = create_app(sessionmaker, FixedOwnerAuthenticator(AUTHOR), member_sessions=MemberSessions(sessionmaker, csrf_key=KEY))
    app.state.stream_poll = 0.05
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    serving = asyncio.create_task(server.serve())
    base = f"http://127.0.0.1:{port}"
    try:
        # uvicorn.Server не публикует событие готовности: опрос флага — единственный способ
        while not server.started:  # noqa: ASYNC110
            await asyncio.sleep(0.05)
        async with httpx.AsyncClient(base_url=base, timeout=15) as a, httpx.AsyncClient(base_url=base, timeout=15) as guest:
            inv = (await a.post(f"/api/sessions/{sid}/invitations")).json()
            info = (await guest.post("/api/member/accept", json={"token": inv["token"], "login": "leaving", "password": "correct-horse"})).json()
            token = None
            for cookie in guest.cookies.jar:
                token = cookie.value
            assert token
            headers = {"Cookie": f"swarm_member={token}"}
            assert [m["login"] for m in (await a.get(f"/api/sessions/{sid}/members")).json()["items"]] == ["leaving"]
            seen: list[str] = []
            first_event = asyncio.Event()

            async def read_stream():
                async with guest.stream("GET", f"/api/member/agents/{task}/stream", headers=headers) as r:
                    assert r.status_code == 200
                    async for line in r.aiter_lines():
                        seen.append(line)
                        if line.startswith("id: 1"):
                            first_event.set()

            reader = asyncio.create_task(read_stream())
            await asyncio.wait_for(first_event.wait(), 8)
            assert (await a.delete(f"/api/sessions/{sid}/members/{info['member_id']}")).status_code == 204
            await asyncio.wait_for(reader, 10)
            assert (await guest.get("/api/member/me", headers=headers)).status_code == 401
            relogin = await guest.post("/api/member/login", json={"login": "leaving", "password": "correct-horse"})
            assert relogin.status_code == 200
            fresh = {"Cookie": "swarm_member=" + [c.value for c in guest.cookies.jar][-1]}
            assert (await guest.get("/api/member/sessions", headers=fresh)).json()["items"] == []
            assert (await guest.get(f"/api/member/agents/{task}/events", headers=fresh)).status_code == 403
            assert (await a.post(f"/api/members/{info['member_id']}/disable")).status_code == 204
            assert (await guest.get("/api/member/me", headers=fresh)).status_code == 401
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, 10)
    async with sessionmaker.begin() as s:
        kept = (await s.execute(text("SELECT count(*) FROM agent_events WHERE task_id = :t"), {"t": task})).scalar_one()
    assert kept == 1


async def test_member_cookie_does_not_open_owner_routes(world, sessionmaker):
    _, sid, task = world
    owners = OwnerSessions(sessionmaker, owner_id=AUTHOR, csrf_key=KEY)
    app = create_app(sessionmaker, CookieSessionAuthenticator(owners), owner_sessions=owners)
    async with owner_client(sessionmaker, AUTHOR) as a:
        inv = (await a.post(f"/api/sessions/{sid}/invitations")).json()
    guest, _ = await _accept(app, inv["token"], "cookie")
    async with aclosing(guest):
        assert (await guest.get("/api/member/me")).status_code == 200
        for path in ("/api/projects", "/api/history", f"/api/agents/{task}/events", f"/api/sessions/{sid}/members"):
            assert (await guest.get(path)).status_code == 401, path
