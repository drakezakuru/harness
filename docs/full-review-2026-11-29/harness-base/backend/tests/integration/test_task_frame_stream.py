"""Frame backlog/reconnect and producer commit-order regression tests."""

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import update
from starlette.requests import Request

from swarmdeck.api.app import create_app
from swarmdeck.api.routes import royal
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.royal import TaskFrame
from swarmdeck.services import frames, journal
from swarmdeck.testing.factories import make_run, make_task

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=9812)
OTHER = uuid.UUID(int=9813)
STAMP = datetime(2026, 1, 1, tzinfo=UTC)


async def seed(owner_engine, sessionmaker, count, terminal=True):
    async with owner_engine.begin() as conn:
        tid = await make_task(conn, created_by=OWNER, **({"state": "done", "result_outcome": "completed"} if terminal else {}))
    async with sessionmaker.begin() as s:
        for i in range(count):
            s.add(TaskFrame(id=uuid.UUID(int=i + 1), task_id=tid, ahash=i, width=1, height=1,
                            webp=b"fixture", created_at=STAMP))
    return tid


def client(sessionmaker, owner=OWNER):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(owner))
    app.state.stream_poll = 0
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def payloads(body, event="frame"):
    return [json.loads(block.split("data: ", 1)[1]) for block in body.split("\n\n") if f"event: {event}\n" in block]


async def test_terminal_250_frames_and_reconnect_and_rest_pages(owner_engine, sessionmaker):
    tid = await seed(owner_engine, sessionmaker, 250)
    async with client(sessionmaker) as c:
        response = await c.get(f"/api/v1/royal/tasks/{tid}/stream")
        assert response.status_code == 200
        items = payloads(response.text)
        assert [x["frame_id"] for x in items] == [str(uuid.UUID(int=i + 1)) for i in range(250)]
        assert response.text.rfind("event: end") > response.text.rfind("event: frame")
        for n in (99, 199, 249):
            replay = await c.get(f"/api/v1/royal/tasks/{tid}/stream", headers={"Last-Event-ID": items[n]["cursor"]})
            assert [x["frame_id"] for x in payloads(replay.text)] == [x["frame_id"] for x in items[n + 1:]]
        first = (await c.get(f"/api/v1/royal/tasks/{tid}/frames")).json()
        assert len(first["frames"]) == 200 and first["has_more"]
        second = (await c.get(f"/api/v1/royal/tasks/{tid}/frames", params={"cursor": first["next_cursor"]})).json()
        assert len(second["frames"]) == 50 and not second["has_more"]
        assert {x["frame_id"] for x in first["frames"]}.isdisjoint(x["frame_id"] for x in second["frames"])
        assert (await c.get(f"/api/v1/royal/tasks/{tid}/frames", params={"cursor": "!"})).status_code == 422
    async with owner_engine.begin() as conn:
        rid = await make_run(conn, tid)
    async with sessionmaker.begin() as s:
        run = await journal.create_session_run(s, task_id=tid, run_id=rid)
        await journal.append_entry(s, uuid.UUID(run.session_id), kind="message", summary="new journal after frames", correlation_id=uuid.uuid4())
    async with client(sessionmaker) as c:
        resumed = await c.get(f"/api/v1/royal/tasks/{tid}/stream", headers={"Last-Event-ID": items[-1]["cursor"]})
        new_entries = payloads(resumed.text, "entry")
        assert len(new_entries) == 1 and payloads(resumed.text) == []
        exhausted = await c.get(f"/api/v1/royal/tasks/{tid}/stream", headers={"Last-Event-ID": new_entries[-1]["cursor"]})
        assert payloads(exhausted.text) == payloads(exhausted.text, "entry") == []
    async with client(sessionmaker, OTHER) as c:
        assert (await c.get(f"/api/v1/royal/tasks/{tid}/stream", params={"cursor": items[0]["cursor"]})).status_code == 404
        assert (await c.get(f"/api/v1/royal/tasks/{tid}/frames", params={"cursor": first["next_cursor"]})).status_code == 404


async def test_live_frame_201_after_first_page_before_terminal(owner_engine, sessionmaker):
    tid = await seed(owner_engine, sessionmaker, 200, terminal=False)
    auth = FixedOwnerAuthenticator(OWNER)
    app = create_app(sessionmaker, auth)
    app.state.stream_poll = 0
    request = Request({"type": "http", "app": app, "headers": [], "query_string": b""})
    response = await royal.task_stream(request, tid, await auth.authenticate(request))
    chunks = []
    seen = 0
    async for chunk in response.body_iterator:
        chunks.append(chunk)
        if "event: frame\n" in chunk:
            seen += 1
            if seen == 200:
                async with sessionmaker.begin() as s:
                    s.add(TaskFrame(id=uuid.UUID(int=201), task_id=tid, ahash=201, width=1, height=1,
                                    webp=b"fixture", created_at=STAMP + timedelta(seconds=1)))
                    await s.execute(update(Task).where(Task.id == tid).values(state="done", result_outcome="completed"))
    body = "".join(chunks)
    assert len(payloads(body)) == 201
    assert payloads(body)[-1]["frame_id"] == str(uuid.UUID(int=201))
    assert body.rfind("event: end") > body.rfind("event: frame")


async def test_capture_commit_order_and_page_waits_for_pending_capture(owner_engine, sessionmaker, monkeypatch):
    tid = await seed(owner_engine, sessionmaker, 0, terminal=False)
    monkeypatch.setattr(frames, "encode", lambda raw: (raw, 1, 1, 0 if raw == b"first" else 255))
    entered = asyncio.Event()

    async def second_capture():
        async with sessionmaker.begin() as s:
            entered.set()
            return await frames.capture(s, tid, b"second")

    async with sessionmaker.begin() as s:
        first = await frames.capture(s, tid, b"first")
        pending = asyncio.create_task(second_capture())
        await entered.wait()
        await asyncio.sleep(0.05)
        assert not pending.done()  # cannot insert/commit a newer frame before first
    second = await asyncio.wait_for(pending, 5)
    async with sessionmaker.begin() as s:
        page = await frames.read_page(s, tid, owner_id=OWNER, limit=1)
        assert page.items[0]["frame_id"] == str(first) and page.has_more
        rest = await frames.read_page(s, tid, owner_id=OWNER, after=page.next_cursor)
        assert rest.items[0]["frame_id"] == str(second)
        assert rest.items[0]["at"] > page.items[0]["at"]

    async def read_pending():
        async with sessionmaker.begin() as s:
            return await frames.read_page(s, tid, owner_id=OWNER, after=rest.next_cursor)

    async with sessionmaker.begin() as s:
        third = await frames.capture(s, tid, b"first")
        reader = asyncio.create_task(read_pending())
        await asyncio.sleep(0.05)
        assert not reader.done()
    fresh = await asyncio.wait_for(reader, 5)
    assert [x["frame_id"] for x in fresh.items] == [str(third)]


async def test_late_journal_committed_with_pending_frame_precedes_terminal_end(owner_engine, sessionmaker, monkeypatch):
    tid = await seed(owner_engine, sessionmaker, 0)
    async with owner_engine.begin() as conn:
        rid = await make_run(conn, tid)
    async with sessionmaker.begin() as s:
        run = await journal.create_session_run(s, task_id=tid, run_id=rid)
    auth = FixedOwnerAuthenticator(OWNER)
    app = create_app(sessionmaker, auth)
    app.state.stream_poll = 0
    request = Request({"type": "http", "app": app, "headers": [], "query_string": b""})
    # Preflight happens before the writer starts; the race is inside the poll.
    response = await royal.task_stream(request, tid, await auth.authenticate(request))
    reached_frame_barrier = asyncio.Event()
    original = frames.read_page

    async def observed_page(*args, **kwargs):
        reached_frame_barrier.set()
        return await original(*args, **kwargs)

    monkeypatch.setattr(frames, "read_page", observed_page)
    monkeypatch.setattr(frames, "encode", lambda raw: (raw, 1, 1, 0))

    async def consume():
        return "".join([chunk async for chunk in response.body_iterator])

    async with sessionmaker.begin() as writer:
        fid = await frames.capture(writer, tid, b"pending")
        await journal.append_entry(writer, uuid.UUID(run.session_id), kind="message",
                                   summary="committed with pending frame", correlation_id=uuid.uuid4())
        reader = asyncio.create_task(consume())
        # Synchronize on the actual code path, not a guessed sleep duration.
        # Before the fix journal was already read empty at this point.
        await asyncio.wait_for(reached_frame_barrier.wait(), 5)
        assert not reader.done()
    body = await asyncio.wait_for(reader, 5)
    assert [x["frame_id"] for x in payloads(body)] == [str(fid)]
    assert [x["summary"] for x in payloads(body, "entry")] == ["committed with pending frame"]
    assert body.rfind("event: end") > body.rfind("event: entry")
    assert body.rfind("event: end") > body.rfind("event: frame")
