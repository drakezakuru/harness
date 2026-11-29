"""Ordinary journal reconnect and root-owned public task reads (private PG)."""

import json
import uuid

import httpx
import pytest
from sqlalchemy import update

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.models.core import Task
from swarmdeck.core.models.journal import SessionRun
from swarmdeck.core.models.royal import TaskFrame
from swarmdeck.services import frames, journal, swarm_ops, task_stream
from swarmdeck.testing.factories import make_run, make_task
from swarmdeck.wire.errors import ErrorCode, SwarmError
from swarmdeck.wire.types import encode_cursor

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=812)
OTHER = uuid.UUID(int=813)


async def seed(owner_engine, sessionmaker, count=1, *, task_id=None, attempt=1):
    async with owner_engine.begin() as conn:
        if task_id is None:
            task_id = await make_task(conn, created_by=OWNER, state="done", result_outcome="completed")
        run_id = await make_run(conn, task_id, attempt_no=attempt, status="finished", lease_state="expired")
    async with sessionmaker.begin() as s:
        run = await journal.create_session_run(s, task_id=task_id, run_id=run_id)
        sid = uuid.UUID(run.session_id)
        for i in range(count):
            await journal.append_entry(s, sid, kind="message", summary=f"entry {attempt}/{i}", correlation_id=uuid.uuid4())
    return task_id, sid, run_id


def client(sessionmaker, owner=OWNER):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(owner))
    app.state.stream_poll = 0
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


def entries(response):
    return [json.loads(block.split("data: ", 1)[1]) for block in response.text.split("\n\n") if "event: entry\n" in block]


async def test_root_owner_controls_feed_frames_and_empty_lists(owner_engine, sessionmaker):
    async with owner_engine.begin() as conn:
        own = await make_task(conn, created_by=OWNER)
        foreign = await make_task(conn, created_by=OTHER)
        # Child creator deliberately differs: existing authorization belongs to root.
        child = await make_task(conn, created_by=OTHER, parent_id=own, root_id=own, source="spawn")
    fid, other_fid = uuid.uuid4(), uuid.uuid4()
    async with sessionmaker.begin() as s:
        for ident, tid in ((fid, child), (other_fid, foreign)):
            s.add(TaskFrame(id=ident, task_id=tid, ahash=1, width=1, height=1, webp=b"synthetic"))
    async with sessionmaker.begin() as s:
        assert {x["task_id"] for x in await swarm_ops.swarm_feed(s, owner_id=OWNER)} == {str(own), str(child)}
        assert {x["task_id"] for x in await swarm_ops.swarm_feed(s, owner_id=OTHER)} == {str(foreign)}
        assert await frames.get_frame(s, fid, owner_id=OWNER) == b"synthetic"
        assert await frames.get_frame(s, fid, owner_id=OTHER) is None
        assert await frames.get_frame(s, other_fid, owner_id=OWNER) is None
        assert await frames.list_frames(s, own, owner_id=OWNER) == []
        assert len(await frames.list_frames(s, child, owner_id=OWNER)) == 1
        with pytest.raises(SwarmError) as exc:
            await frames.list_frames(s, child, owner_id=OTHER)
        assert exc.value.code == ErrorCode.not_found
    async with client(sessionmaker) as c:
        assert {x["task_id"] for x in (await c.get("/api/v1/royal/feed")).json()["items"]} == {str(own), str(child)}
        assert (await c.get(f"/api/v1/royal/frames/{other_fid}")).status_code == 404
        assert (await c.get(f"/api/v1/royal/tasks/{foreign}/frames")).status_code == 404
        assert (await c.get(f"/api/v1/royal/frames/{fid}")).content == b"synthetic"


@pytest.mark.parametrize("count", [101, 250])
async def test_terminal_stream_drains_and_reconnects(owner_engine, sessionmaker, count):
    tid, sid, rid = await seed(owner_engine, sessionmaker, count)
    async with client(sessionmaker) as c:
        response = await c.get(f"/api/v1/royal/tasks/{tid}/stream")
        assert response.status_code == 200
        rows = entries(response)
        assert len(rows) == count
        assert len({x["event_id"] for x in rows}) == count
        assert all(x["session_id"] == str(sid) and x["run_id"] == str(rid) and x["attempt_no"] == 1 for x in rows)
        assert response.text.count("event: end\n") == 1
        assert response.text.rfind("event: end\n") > response.text.rfind("event: entry\n")
        assert all(f"id: {x['cursor']}\n" in response.text for x in rows)
        resumed = await c.get(f"/api/v1/royal/tasks/{tid}/stream", headers={"Last-Event-ID": rows[99]["cursor"]})
        assert [x["event_id"] for x in entries(resumed)] == [x["event_id"] for x in rows[100:]]
        assert entries(await c.get(f"/api/v1/royal/tasks/{tid}/stream", params={"cursor": rows[-1]["cursor"]})) == []
        _, sid2, rid2 = await seed(owner_engine, sessionmaker, task_id=tid, attempt=2)
        new = entries(await c.get(f"/api/v1/royal/tasks/{tid}/stream", params={"cursor": rows[-1]["cursor"]}))
        assert len(new) == 1 and new[0]["seq"] == 1 and new[0]["attempt_no"] == 2
        assert new[0]["session_id"] == str(sid2) and new[0]["run_id"] == str(rid2)
        assert new[0]["event_id"] not in {x["event_id"] for x in rows}


async def test_two_sessions_seq_one_and_late_older_session(owner_engine, sessionmaker):
    tid, sid, _ = await seed(owner_engine, sessionmaker)
    _, sid2, _ = await seed(owner_engine, sessionmaker, task_id=tid, attempt=2)
    async with sessionmaker.begin() as s:
        first = await task_stream.read(s, owner_id=OWNER, task_id=tid, limit=1)
        assert first.has_more
        second = await task_stream.read(s, owner_id=OWNER, task_id=tid, after=first.next_cursor, limit=1)
        assert not second.has_more
        assert first.items[0]["seq"] == second.items[0]["seq"] == 1
        assert first.items[0]["session_id"] != second.items[0]["session_id"]
        await journal.append_entry(s, sid, kind="message", summary="late older session", correlation_id=uuid.uuid4())
    async with sessionmaker.begin() as s:
        late = await task_stream.read(s, owner_id=OWNER, task_id=tid, after=second.next_cursor)
        assert [(x["session_id"], x["seq"]) for x in late.items] == [(str(sid), 2)]
        assert not late.has_more
        assert sid != sid2


async def test_cursor_validation_owner_denial_and_retention(owner_engine, sessionmaker, owner_sessionmaker):
    tid, sid, _ = await seed(owner_engine, sessionmaker)
    future = task_stream._encode(tid, {sid: 2})
    missing = task_stream._encode(tid, {uuid.uuid4(): 1})
    wrong_task = task_stream._encode(uuid.uuid4(), {})
    malformed = ["1", "not a cursor", "!", wrong_task, encode_cursor(json.dumps([True, tid.hex, {}]).encode()),
                 encode_cursor(json.dumps([1, tid.hex, {sid.hex: True}]).encode())]
    async with client(sessionmaker) as c:
        for cursor in malformed:
            assert (await c.get(f"/api/v1/royal/tasks/{tid}/stream", params={"cursor": cursor})).status_code == 422
        for cursor in (future, missing):
            assert (await c.get(f"/api/v1/royal/tasks/{tid}/stream", params={"cursor": cursor})).status_code == 410
    async with client(sessionmaker, OTHER) as c:
        for cursor in (future, "!"):
            response = await c.get(f"/api/v1/royal/tasks/{tid}/stream", params={"cursor": cursor})
            assert response.status_code == 404
            assert "event: entry" not in response.text
    async with sessionmaker.begin() as s:
        with pytest.raises(SwarmError) as exc:
            await task_stream.read(s, owner_id=OTHER, task_id=tid, after="!")
        assert exc.value.code == ErrorCode.not_found
    async with owner_sessionmaker.begin() as s:
        await s.execute(update(SessionRun).where(SessionRun.session_id == sid).values(entries_truncated=True))
    async with client(sessionmaker) as c:
        assert (await c.get(f"/api/v1/royal/tasks/{tid}/stream")).status_code == 410


async def test_revoked_ownership_denies_next_page(owner_engine, sessionmaker):
    tid, _, _ = await seed(owner_engine, sessionmaker)
    async with sessionmaker.begin() as s:
        page = await task_stream.read(s, owner_id=OWNER, task_id=tid)
    async with owner_engine.begin() as conn:
        await conn.execute(update(Task).where(Task.id == tid).values(created_by=OTHER))
    async with sessionmaker.begin() as s:
        with pytest.raises(SwarmError) as exc:
            await task_stream.read(s, owner_id=OWNER, task_id=tid, after=page.next_cursor)
        assert exc.value.code == ErrorCode.not_found
