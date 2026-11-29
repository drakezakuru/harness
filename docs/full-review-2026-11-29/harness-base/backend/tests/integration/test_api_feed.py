"""HTTP: лента, snapshot и расход для панели (C09, C07), на PostgreSQL."""

import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator, FixedOwnerAuthenticator

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=41)
KEY = b"k" * 32


def make_client(sessionmaker, authenticator=None, key=KEY):
    app = create_app(sessionmaker, authenticator or FixedOwnerAuthenticator(OWNER), feed_signing_key=key)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def create(goal="собрать данные", **kw):
    return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": None,
            "payload": {"goal": goal, "role": "auto", "important": False, "input_artifact_ids": [],
                        "template_id": None, "template_revision": None, **kw}}


async def test_snapshot_system_lists_tasks_and_cursor_feeds_followups(sessionmaker):
    async with make_client(sessionmaker) as client:
        first = (await client.post("/api/tasks", json=create())).json()["result"]["task_id"]
        snap = await client.get("/api/snapshot")
        assert snap.status_code == 200, snap.text
        body = snap.json()
        assert body["scope"] == "system" and set(body["entities"]) == {"system", "tasks", "approvals"}
        assert [t["task_id"] for t in body["entities"]["tasks"]["items"]] == [first]
        assert body["entities"]["approvals"]["items"] == []

        second = (await client.post("/api/tasks", json=create("вторая"))).json()["result"]["task_id"]
        page = await client.get("/api/feed", params={"cursor": body["cursor"]})
        assert page.status_code == 200, page.text
        refs = {e["entity_ref"]["id"] for e in page.json()["items"]}
        assert second in refs and first not in refs


async def test_snapshot_task_scope_and_argument_rules(sessionmaker):
    async with make_client(sessionmaker) as client:
        tid = (await client.post("/api/tasks", json=create())).json()["result"]["task_id"]
        snap = await client.get("/api/snapshot", params={"scope": "task", "task_id": tid})
        assert snap.status_code == 200, snap.text
        assert snap.json()["entities"]["task"]["task_id"] == tid and snap.json()["entities"]["children"]["items"] == []
        assert (await client.get("/api/snapshot", params={"scope": "task"})).status_code == 422
        assert (await client.get("/api/snapshot", params={"task_id": tid})).status_code == 422
        assert (await client.get("/api/feed", params={"cursor": "AAAA"})).status_code in (400, 410, 422)
        assert (await client.get("/api/feed", params={"limit": 0})).status_code == 422


async def test_usage_endpoints_and_validation(sessionmaker):
    async with make_client(sessionmaker) as client:
        usage = await client.get("/api/usage", params={"range": "7d", "bucket": "day"})
        assert usage.status_code == 200, usage.text
        assert usage.json()["by_model"] == []
        raw = await client.get("/api/usage/raw", params={"tail": 5})
        assert raw.status_code == 200 and raw.json()["items"] == []
        assert (await client.get("/api/usage", params={"range": "2y"})).status_code == 422
        assert (await client.get("/api/usage/raw", params={"tail": 501})).status_code == 422


async def test_feed_requires_owner_and_signing_key(sessionmaker):
    async with make_client(sessionmaker, DenyAllAuthenticator()) as anon:
        for path in ("/api/feed", "/api/snapshot", "/api/usage", "/api/usage/raw"):
            assert (await anon.get(path)).status_code in (401, 403), path
    async with make_client(sessionmaker, key=None) as client:
        assert (await client.get("/api/feed")).status_code == 503


async def test_sse_requires_cursor_and_rejects_conflicting_last_event_id(sessionmaker):
    async with make_client(sessionmaker) as client:
        assert (await client.get("/sse/events")).status_code == 422
        snap = (await client.get("/api/snapshot")).json()
        conflict = await client.get(
            "/sse/events", params={"cursor": snap["cursor"]}, headers={"Last-Event-ID": snap["cursor"] + "x"}
        )
        assert conflict.status_code in (410, 422), conflict.text
        assert (await client.get("/sse/events", params={"cursor": "AAAA"})).status_code in (403, 410, 422)


async def test_stream_events_emits_frames_heartbeat_and_closes_on_revoked_session(sessionmaker):
    from swarmdeck.api.sse import stream_events
    from swarmdeck.wire.c09_feed import FeedFilter
    from swarmdeck.wire.errors import ErrorCode, SwarmError

    async with make_client(sessionmaker) as client:
        cursor = (await client.get("/api/snapshot")).json()["cursor"]
        task_id = (await client.post("/api/tasks", json=create())).json()["result"]["task_id"]

    revoked = False

    async def authorized():
        if revoked:
            raise SwarmError(ErrorCode.unauthenticated)

    stream = stream_events(
        sessionmaker, principal_id=str(OWNER), signing_key=KEY, cursor=cursor, filters=FeedFilter(),
        still_authorized=authorized, poll_seconds=0.01, heartbeat_seconds=0.02, auth_recheck_seconds=0.0,
    )
    frames = []
    async for frame in stream:
        frames.append(frame)
        if len(frames) > 1 and frame.startswith(": heartbeat"):
            break
    assert frames[0] == ": heartbeat\n\n"  # соединение открывается сразу, не после первого события
    assert any(f.startswith("event: ") and task_id in f for f in frames[1:-1])
    assert all("\nid: " in f for f in frames[1:-1])
    revoked = True
    assert [f async for f in stream] == []
