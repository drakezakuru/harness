"""C19 ownership and public serialization; synthetic inputs, no external fetches."""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from dontdo.guards.secrets import REDACTED
from swarmdeck.agents.loop import ToolRefused
from swarmdeck.agents.service_port import ServicePort
from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator, FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.feeds import FeedItemRow, InfoFeed
from swarmdeck.core.models.telegram import TelegramRegistry
from swarmdeck.services import feed_readers, feeds
from swarmdeck.wire.c19_feeds import FeedHealth
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER_A, OWNER_B = uuid.UUID(int=0xC191), uuid.UUID(int=0xC192)


def command(payload, revision=None):
    return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": revision, "payload": payload}


@pytest.fixture
async def inventory(sessionmaker):
    ids = {}
    async with transaction(sessionmaker) as session:
        for index, (name, owner) in enumerate((("shared", None), ("alice", OWNER_A), ("bob", OWNER_B))):
            registry_id = uuid.uuid4() if owner else None
            if owner:
                session.add(TelegramRegistry(id=registry_id, owner_id=owner, kind="source", label=name))
                await session.flush()
            # Ownership follows the registry even if platform is not Telegram.
            feed = await feeds.create_feed(session, {
                "platform": "rss", "url_or_handle": f"https://{name}.example/feed.xml",
                "title": name, "language": ("en", "ru", "zh")[index], "enabled": True,
            }, telegram_registry_id=registry_id)
            fid = uuid.UUID(feed.feed_id)
            ids[name] = fid
            session.add(FeedItemRow(
                id=uuid.uuid4(), feed_id=fid, external_id=name, title=name, body=f"body {name}",
                # Foreign rows are newer: filtering must precede limit.
                fetched_at=datetime.now(UTC) + timedelta(minutes=index),
            ))
    return ids


def client_for(sm, owner):
    app = create_app(sm, FixedOwnerAuthenticator(owner), feed_signing_key=b"t" * 32)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.mark.parametrize("owner,own,foreign", [(OWNER_A, "alice", "bob"), (OWNER_B, "bob", "alice")])
async def test_http_lists_facets_search_and_foreign_paths(sessionmaker, inventory, owner, own, foreign):
    async with client_for(sessionmaker, owner) as client:
        response = await client.get("/api/feeds")
        assert response.status_code == 200
        data = response.json()
        assert {f["feed_id"] for f in data["items"]} == {str(inventory[own]), str(inventory["shared"])}
        assert data["facets"]["platform"] == {"rss": 2}
        assert sum(data["facets"]["language"].values()) == 2
        foreign_language = "zh" if foreign == "bob" else "ru"
        assert foreign_language not in data["facets"]["language"]
        empty = (await client.get("/api/feeds", params={"q": foreign})).json()
        assert empty["items"] == [] and all(not v for v in empty["facets"].values())
        recent = await client.get("/api/feeds/items", params={"since": "2020-01-01T00:00:00.000000Z"})
        assert recent.status_code == 200
        assert {i["feed_id"] for i in recent.json()["items"]} == {str(inventory[own]), str(inventory["shared"])}
        assert (await client.get(f"/api/feeds/{inventory[own]}/items")).status_code == 200
        for fid in (inventory[foreign], uuid.uuid4()):
            assert (await client.get(f"/api/feeds/{fid}/items")).status_code == 404
        limited = (await client.get("/api/feeds/items", params={"limit": 1})).json()
        assert [i["feed_id"] for i in limited["items"]] == [str(inventory[own])]


async def test_service_default_is_shared_only_and_system_scope_is_explicit(sessionmaker, inventory):
    async with transaction(sessionmaker) as session:
        assert {f.feed_id for f in (await feeds.list_feeds(session)).items} == {str(inventory["shared"])}
        assert {i.feed_id for i in await feeds.list_items(session)} == {str(inventory["shared"])}
        assert {i["feed"] for i in await feeds.read_for_agent(session)} == {"shared"}
        assert len((await feeds.list_feeds(session, system=True)).items) == 3
        assert len(await feeds.list_items(session, system=True)) == 3
        assert len(await feeds.read_for_agent(session, system=True)) == 3
        with pytest.raises(ValueError, match="mutually exclusive"):
            await feeds.list_feeds(session, owner_id=OWNER_A, system=True)
        for read in (feeds.get_feed, feeds.list_items, feeds.read_for_agent):
            with pytest.raises(SwarmError) as caught:
                await read(session, feed_id=str(inventory["bob"]), owner_id=OWNER_A)
            assert caught.value.code is ErrorCode.not_found


@pytest.mark.parametrize("owner,own,foreign", [(OWNER_A, "alice", "bob"), (OWNER_B, "bob", "alice")])
async def test_agent_search_source_ids_and_real_port_owner_scope(sessionmaker, inventory, owner, own, foreign):
    async with transaction(sessionmaker) as session:
        result = await feeds.read_for_agent(session, owner_id=owner, limit=1)
        assert [r["feed"] for r in result] == [own]
        assert await feeds.read_for_agent(session, owner_id=owner, query=foreign) == []
        assert len(await feeds.read_for_agent(session, owner_id=owner, feed_id=str(inventory[own]))) == 1
        assert await feeds.read_for_agent(session, owner_id=owner, platform="telegram") == []
    port = ServicePort(
        sessionmaker, task_id=uuid.uuid4(), run_id=uuid.uuid4(), run_token="synthetic",
        owner_id=owner, capabilities=("feeds.read",), chat_fn=None, storage=None, producer_id=uuid.uuid4(),
    )
    result = await port.feed_read(None, None, None, 10)
    assert {r["feed"] for r in json.loads(result.text)} == {own, "shared"}
    with pytest.raises(ToolRefused):
        await port.feed_read(None, str(inventory[foreign]), None, 10)
    port._capabilities = frozenset()
    with pytest.raises(ToolRefused):
        await port.feed_read(None, None, None, 10)


async def test_foreign_mutations_are_404_before_collector_and_revision_disclosure(sessionmaker, inventory, monkeypatch):
    called = []

    async def read(*args, **kwargs):
        called.append(args)
        raise AssertionError("foreign collection must not start")

    monkeypatch.setattr(feed_readers, "read_feed", read)
    async with client_for(sessionmaker, OWNER_A) as client:
        fid = inventory["bob"]
        patch = await client.patch(f"/api/feeds/{fid}", json=command({"title": "changed"}, "999"))
        assert patch.status_code == 404 and "current_revision" not in patch.json()
        run = await client.post(f"/api/feeds/{fid}/run", json=command({}))
        assert run.status_code == 404
        # Query/body cannot opt public requests into the trusted system scope.
        run = await client.post(f"/api/feeds/{fid}/run?system=true", json=command({"system": True, "owner_id": str(OWNER_B)}))
        assert run.status_code == 404
        own = await client.patch(f"/api/feeds/{inventory['alice']}", json=command({"notes": "own update"}, "1"))
        assert own.status_code == 200
        shared = await client.patch(f"/api/feeds/{inventory['shared']}", json=command({"notes": "shared update"}, "1"))
        assert shared.status_code == 200
    assert called == []
    with pytest.raises(SwarmError) as caught:
        await feeds.run_feed(sessionmaker, fid, fetch=None, owner_id=OWNER_A)
    assert caught.value.code is ErrorCode.not_found
    async with transaction(sessionmaker) as session:
        row = await session.get(InfoFeed, fid)
        assert row.title == "bob" and row.revision == 1 and row.last_run_at is None


async def test_redaction_covers_all_public_strings_without_mutating_raw_collection(sessionmaker, owner_sessionmaker, inventory, monkeypatch):
    secret = "sk-" + "Q" * 32
    target = "https://shared.example/" + secret
    # Fixture setup only; runtime correctly has no UPDATE grant on feed_items.
    async with transaction(owner_sessionmaker) as session:
        row = await session.get(InfoFeed, inventory["shared"])
        row.url_or_handle, row.title, row.notes = target, secret, secret
        row.tags, row.health_detail, row.lolz_source_ref = [secret], secret, secret
        item = await session.scalar(select(FeedItemRow).where(FeedItemRow.feed_id == row.id))
        item.title, item.body, item.external_id, item.url = secret, "x" * 490 + " " + secret, secret, target
    async with client_for(sessionmaker, OWNER_A) as client:
        for path in ("/api/feeds", "/api/feeds/items", f"/api/feeds/{inventory['shared']}/items"):
            response = await client.get(path)
            assert response.status_code == 200
            assert secret not in response.text and REDACTED in response.text
        items = (await client.get(f"/api/feeds/{inventory['shared']}/items")).json()["items"]
        assert items[0]["url"] is None
        patched = await client.patch(f"/api/feeds/{inventory['shared']}", json=command({"notes": secret}, "1"))
        assert patched.status_code == 200 and secret not in patched.text
        created = await client.post("/api/feeds", json=command({"platform": "rss", "url_or_handle": "https://created.example/feed", "title": secret}))
        assert created.status_code == 201 and secret not in created.text
    async with transaction(sessionmaker) as session:
        preview = await feeds.read_for_agent(session, owner_id=OWNER_A, feed_id=str(inventory["shared"]))
        assert secret not in json.dumps(preview) and "sk-Q" not in preview[0]["text"]
        assert preview[0]["url"] is None
        row = await session.get(InfoFeed, inventory["shared"])
        assert row.title == secret and row.url_or_handle == target
    captured = []

    async def read(platform, url, **kwargs):
        captured.append(url)
        return feed_readers.ReadOutcome(health=FeedHealth.error, detail=secret)

    monkeypatch.setattr(feed_readers, "read_feed", read)
    async with client_for(sessionmaker, OWNER_A) as client:
        run = await client.post(f"/api/feeds/{inventory['shared']}/run", json=command({}))
        assert run.status_code == 200 and secret not in run.text
    assert captured == [target]
    nested = feeds._public_value({"meta": [{"api_key": "short synthetic", "label": secret}]})
    assert nested == {"meta": [{"api_key": REDACTED, "label": REDACTED}]}


async def test_global_background_sweep_preserves_linked_feeds(sessionmaker, inventory, monkeypatch):
    captured = []

    async def read(platform, url, **kwargs):
        captured.append(url)
        return feed_readers.ReadOutcome(health=FeedHealth.ok, detail=None)

    monkeypatch.setattr(feed_readers, "read_feed", read)
    result = await feeds.sweep(sessionmaker, fetch=None)
    assert result == {"feeds": 3, "new_items": 0, "failed": 0}
    assert len(captured) == 3
    async with transaction(sessionmaker) as session:
        assert all(row.last_run_at is not None for row in await session.scalars(select(InfoFeed)))


async def test_anonymous_cannot_read_or_write(sessionmaker, inventory):
    app = create_app(sessionmaker, DenyAllAuthenticator(), feed_signing_key=b"t" * 32)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for path in ("/api/feeds", "/api/feeds/items", f"/api/feeds/{inventory['alice']}/items"):
            assert (await client.get(path)).status_code in {401, 403}
        assert (await client.post(f"/api/feeds/{inventory['alice']}/run", json=command({}))).status_code in {401, 403}
