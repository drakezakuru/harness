"""HTTP: черновики постов канала — только владелец, правка/одобрение, отправки нет (PostgreSQL)."""

import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator, FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.services import posts as service
from swarmdeck.wire.errors import SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=202)
OTHER = uuid.UUID(int=203)


def make(sessionmaker, auth, *, sending=False):
    app = create_app(sessionmaker, auth)
    if sending:
        class W:
            class config:
                external_sending = True
        app.state.telegram_worker = W()
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.fixture
async def client(sessionmaker):
    async with make(sessionmaker, FixedOwnerAuthenticator(OWNER)) as c:
        yield c


async def new(client, html="<b>Привет</b>\n\nтекст"):
    r = await client.post("/api/posts", json={"html": html, "title": "t"})
    assert r.status_code == 201, r.text
    return r.json()["data"]


async def test_create_list_get_and_structure(client):
    p = await new(client)
    assert p["status"] == "draft" and p["revision"] == 1 and p["source"] == "manual"
    assert p["visible_length"] == len("Привет\n\nтекст") and p["limit"] == 4096 and p["can_approve"]
    s = await client.post("/api/posts", json={"structure": {"title": "T", "blocks": [{"type": "paragraph", "text": "a & b"}]}})
    assert "a &amp; b" in s.json()["data"]["html"]
    items = (await client.get("/api/posts")).json()["data"]["items"]
    assert len(items) == 2
    assert (await client.get(f"/api/posts/{p['id']}")).json()["data"]["id"] == p["id"]
    assert (await client.get("/api/posts", params={"status": "approved"})).json()["data"]["items"] == []
    assert (await client.get(f"/api/posts/{uuid.uuid4()}")).status_code == 404


async def test_invalid_html_rejected(client):
    for body in ({"html": "<script>x</script>"}, {"html": "<b>x"}, {"html": "x" * 4097}, {}, {"html": "a", "structure": {}}):
        r = await client.post("/api/posts", json=body)
        assert r.status_code in (400, 422), (body, r.text)


async def test_edit_revision_and_validation(client):
    p = await new(client)
    r = await client.patch(f"/api/posts/{p['id']}", json={"html": "<i>новое</i>", "expected_revision": 1})
    assert r.json()["data"]["revision"] == 2 and r.json()["data"]["html"] == "<i>новое</i>"
    stale = await client.patch(f"/api/posts/{p['id']}", json={"html": "<i>x</i>", "expected_revision": 1})
    assert stale.status_code == 409
    bad = await client.patch(f"/api/posts/{p['id']}", json={"html": "<p>x</p>", "expected_revision": 2})
    assert bad.status_code in (400, 422)
    assert (await client.get(f"/api/posts/{p['id']}")).json()["data"]["html"] == "<i>новое</i>"


async def test_approve_sending_off_keeps_approved_with_note(client):
    p = await new(client)
    r = (await client.post(f"/api/posts/{p['id']}/approve", json={"expected_revision": 1})).json()["data"]
    assert r["status"] == "approved" and r["note"] == "внешняя отправка выключена"
    assert r["approved_at"] and r["sent_at"] is None and r["sending_enabled"] is False
    again = await client.post(f"/api/posts/{p['id']}/approve", json={"expected_revision": r["revision"]})
    assert again.status_code == 409
    e = (await client.patch(f"/api/posts/{p['id']}", json={"html": "<b>правка</b>", "expected_revision": r["revision"]})).json()["data"]
    assert e["status"] == "draft" and e["approved_at"] is None


async def test_approve_with_sending_enabled_still_not_sent(sessionmaker):
    async with make(sessionmaker, FixedOwnerAuthenticator(OWNER), sending=True) as c:
        p = await new(c)
        r = (await c.post(f"/api/posts/{p['id']}/approve", json={"expected_revision": 1})).json()["data"]
        assert r["status"] == "approved" and r["sent_at"] is None and "очередь" in r["note"]


async def test_reject_and_terminal(client):
    p = await new(client)
    r = (await client.post(f"/api/posts/{p['id']}/reject", json={"expected_revision": 1, "reason": "слабо"})).json()["data"]
    assert r["status"] == "rejected" and r["note"] == "слабо" and not r["can_edit"]
    assert (await client.post(f"/api/posts/{p['id']}/approve", json={"expected_revision": r["revision"]})).status_code == 409
    assert (await client.patch(f"/api/posts/{p['id']}", json={"html": "x", "expected_revision": r["revision"]})).status_code == 409


async def test_validate_endpoint(client):
    ok = (await client.post("/api/posts/validate", json={"html": "<b>x</b>"})).json()["data"]
    assert ok["ok"] and ok["visible_length"] == 1
    bad = (await client.post("/api/posts/validate", json={"html": "<b>x" + "y" * 1100, "caption": True})).json()["data"]
    assert not bad["ok"] and bad["limit"] == 1024 and len(bad["errors"]) == 2


async def test_owner_isolation_and_auth(sessionmaker, client):
    p = await new(client)
    async with make(sessionmaker, FixedOwnerAuthenticator(OTHER)) as other:
        assert (await other.get(f"/api/posts/{p['id']}")).status_code == 404
        assert (await other.get("/api/posts")).json()["data"]["items"] == []
    async with make(sessionmaker, DenyAllAuthenticator()) as anon:
        assert (await anon.get("/api/posts")).status_code in (401, 403)
        assert (await anon.post("/api/posts", json={"html": "x"})).status_code in (401, 403)


async def test_mark_result_only_after_approval(sessionmaker, client):
    p = await new(client)
    pid = uuid.UUID(p["id"])
    async with transaction(sessionmaker) as s:
        with pytest.raises(SwarmError):
            await service.mark_result(s, OWNER, pid, sent=True)
    await client.post(f"/api/posts/{p['id']}/approve", json={"expected_revision": 1})
    async with transaction(sessionmaker) as s:
        row = await service.mark_result(s, OWNER, pid, sent=False, error="boom")
        assert row.status == "failed" and row.error == "boom"
