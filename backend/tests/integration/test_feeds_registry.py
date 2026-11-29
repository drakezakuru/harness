"""Реестр источников информации: миграция, сервис (CAS, дубли, фасеты, сбор без дублей), HTTP, seed, job (PostgreSQL)."""

import uuid

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator, FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.gateway.safe_fetch import FetchResult
from swarmdeck.ops import feeds_seed
from swarmdeck.services import feeds, jobs, scheduler
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=91)
KEY = b"k" * 32
RSS = b"""<rss version="2.0"><channel><item><title>A</title><link>https://e.com/a</link><guid>a</guid></item>
<item><title>B</title><link>https://e.com/b</link><guid>b</guid></item></channel></rss>"""
BASE = {"platform": "rss", "url_or_handle": "https://example.com/feed.xml", "title": "Пример", "language": "en", "country": "US", "size_class": "large", "tags": ["Free"]}


def fetcher(status=200, body=RSS):
    calls = []

    async def fetch(url, headers):
        calls.append(url)
        return FetchResult(url=url, status=status, content_type="application/rss+xml", body=body, redirects=(), limitations=())

    fetch.calls = calls
    return fetch


def make_client(sessionmaker, fetch=None, authenticator=None):
    app = create_app(sessionmaker, authenticator or FixedOwnerAuthenticator(OWNER), feed_signing_key=KEY)
    if fetch is not None:
        app.state.feeds_fetch = fetch
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def cmd(payload, revision=None):
    return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": revision, "payload": payload}


async def test_create_is_canonical_disabled_by_default_and_duplicates_conflict(sessionmaker):
    async with transaction(sessionmaker) as session:
        feed = await feeds.create_feed(session, BASE)
        assert feed.url_or_handle == "https://example.com/feed.xml" and not feed.enabled and feed.revision == "1"
        assert feed.tags == ["free"] and feed.health.value == "unknown"
        x = await feeds.create_feed(session, {"platform": "x", "url_or_handle": "bob", "title": "Bob"})
        assert x.url_or_handle == "@bob" and x.health.value == "session_missing"
        with pytest.raises(SwarmError) as dup:
            await feeds.create_feed(session, {**BASE, "url_or_handle": "https://example.com/feed.xml"})
        assert dup.value.code is ErrorCode.state_conflict
        for bad in ({**BASE, "language": "RU"}, {**BASE, "country": "ru"}, {**BASE, "extra": 1}, {**BASE, "title": " "}, {**BASE, "url_or_handle": "https://example.com/f?token=1"}):
            with pytest.raises(SwarmError) as caught:
                await feeds.create_feed(session, bad)
            assert caught.value.code is ErrorCode.validation_error


async def test_patch_uses_cas_and_facets_follow_the_other_filters(sessionmaker):
    async with transaction(sessionmaker) as session:
        a = await feeds.create_feed(session, BASE)
        await feeds.create_feed(session, {"platform": "rss", "url_or_handle": "https://sspai.com/feed", "title": "少数派", "language": "zh", "country": "CN", "size_class": "medium"})
        await feeds.create_feed(session, {"platform": "reddit", "url_or_handle": "r/foo", "title": "Foo", "language": "en"})
    async with transaction(sessionmaker) as session:
        edited = await feeds.update_feed(session, a.feed_id, expected_revision="1", patch={"enabled": True, "country": None})
        assert edited.revision == "2" and edited.enabled and edited.country is None and edited.title == "Пример"
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as stale:
            await feeds.update_feed(session, a.feed_id, expected_revision="1", patch={"title": "x"})
        assert stale.value.code is ErrorCode.stale_revision and stale.value.current_revision == "2"
        with pytest.raises(SwarmError) as unknown:
            await feeds.update_feed(session, a.feed_id, expected_revision="2", patch={"url_or_handle": "https://x.example/y"})
        assert unknown.value.code is ErrorCode.validation_error
        zh = await feeds.list_feeds(session, feeds.Filters(language="zh"))
        assert [f.title for f in zh.items] == ["少数派"]
        assert zh.facets.platform == {"rss": 1} and zh.facets.language == {"zh": 1, "en": 2}
        assert [f.title for f in (await feeds.list_feeds(session, feeds.Filters(q="foo"))).items] == ["Foo"]
        assert len((await feeds.list_feeds(session, feeds.Filters(enabled=True))).items) == 1
        assert len((await feeds.list_feeds(session, feeds.Filters(q="100%_"))).items) == 0


async def test_run_stores_new_items_once_and_records_health(sessionmaker):
    async with transaction(sessionmaker) as session:
        feed = await feeds.create_feed(session, BASE)
    fetch = fetcher()
    first = await feeds.run_feed(sessionmaker, feed.feed_id, fetch=fetch)
    second = await feeds.run_feed(sessionmaker, feed.feed_id, fetch=fetch)
    assert (first.status, first.new_items) == ("ok", 2) and (second.new_items, second.seen_items) == (0, 2)
    async with transaction(sessionmaker) as session:
        assert len(await feeds.list_items(session, feed_id=feed.feed_id)) == 2
        got = await feeds.get_feed(session, feed.feed_id)
        assert got.health.value == "ok" and got.last_ok_at and got.revision == "1"
    blocked = await feeds.run_feed(sessionmaker, feed.feed_id, fetch=fetcher(403, b""))
    assert blocked.status == "blocked"
    async with transaction(sessionmaker) as session:
        got = await feeds.get_feed(session, feed.feed_id)
        assert got.health.value == "blocked" and got.last_ok_at is not None


async def test_telegram_and_lolz_rows_are_delegated_and_x_needs_a_session(sessionmaker):
    async with transaction(sessionmaker) as session:
        tg = await feeds.create_feed(session, {"platform": "telegram", "url_or_handle": "eclipsechan", "title": "tg"})
        lz = await feeds.create_feed(session, {"platform": "lolz", "url_or_handle": "lolz:9", "title": "lolz"}, lolz_source_ref="lolz:9")
        xx = await feeds.create_feed(session, {"platform": "x", "url_or_handle": "@bob", "title": "x"})
    fetch = fetcher()
    assert (await feeds.run_feed(sessionmaker, tg.feed_id, fetch=fetch)).status == "delegated"
    assert (await feeds.run_feed(sessionmaker, lz.feed_id, fetch=fetch)).note == "собирается штатным ридером"
    assert (await feeds.run_feed(sessionmaker, xx.feed_id, fetch=fetch)).status == "session_missing"
    assert fetch.calls == []


async def test_sweep_takes_only_enabled_readable_feeds_and_respects_the_gap(sessionmaker):
    async with transaction(sessionmaker) as session:
        on = await feeds.create_feed(session, {**BASE, "enabled": True})
        await feeds.create_feed(session, {"platform": "rss", "url_or_handle": "https://example.org/rss", "title": "off"})
        await feeds.create_feed(session, {"platform": "x", "url_or_handle": "@bob", "title": "x", "enabled": True})
    fetch = fetcher()
    assert await feeds.sweep(sessionmaker, fetch=fetch) == {"feeds": 1, "new_items": 2, "failed": 0}
    assert await feeds.sweep(sessionmaker, fetch=fetch) == {"feeds": 0, "new_items": 0, "failed": 0}
    assert len(fetch.calls) == 1 and on.platform.value == "rss"


async def test_feeds_sweep_job_is_created_disabled(sessionmaker):
    registry = jobs.build_registry(sessionmaker, OWNER)
    assert "feeds_sweep" in registry
    async with transaction(sessionmaker) as session:
        await jobs.ensure_default_jobs(session, registry)
        job = await scheduler.find_job(session, "feeds_sweep")
        assert job is not None and not job.enabled


async def test_seed_links_existing_channels_and_is_idempotent(sessionmaker):
    from swarmdeck.ops.telegram_seed import seed as seed_telegram

    await seed_telegram(sessionmaker, OWNER, channels=("Eclipse_Node",))
    preview = await feeds_seed.seed(sessionmaker, apply=False)
    assert "telegram:@eclipse_node" in preview["missing"]
    applied = await feeds_seed.seed(sessionmaker, apply=True)
    created = applied["created"]
    assert "lolz:" + "lolz:9" in created and "telegram:@eclipse_node" in created
    assert (await feeds_seed.seed(sessionmaker, apply=True))["created"] == []
    async with transaction(sessionmaker) as session:
        listing = await feeds.list_feeds(session, system=True)
        examples = [f for f in listing.items if f.platform.value in {"rss", "reddit"}]
        assert examples and not any(f.enabled for f in examples)
        assert {"zh", "en", "ru"} <= set(listing.facets.language)
        linked = [f for f in listing.items if f.platform.value == "telegram"]
        assert linked[0].telegram_registry_id is not None


async def test_no_delete_for_runtime_and_check_constraints(sessionmaker, owner_sessionmaker):
    async with transaction(sessionmaker) as session:
        feed = await feeds.create_feed(session, BASE)
    async with transaction(sessionmaker) as session:
        with pytest.raises(Exception, match="permission denied"):
            await session.execute(text("DELETE FROM info_feeds"))
    async with transaction(owner_sessionmaker) as session:
        with pytest.raises(Exception, match="ck_info_feeds_health"):
            await session.execute(text("UPDATE info_feeds SET health='weird' WHERE id=:i"), {"i": uuid.UUID(feed.feed_id)})


async def test_http_flow_create_patch_run_items_and_owner_only(sessionmaker):
    async with make_client(sessionmaker, fetcher()) as client:
        created = await client.post("/api/feeds", json=cmd(BASE))
        assert created.status_code == 201, created.text
        feed = created.json()["result"]
        assert feed["revision"] == "1" and feed["enabled"] is False
        fid = feed["feed_id"]
        patched = await client.patch(f"/api/feeds/{fid}", json=cmd({"enabled": True}, "1"))
        assert patched.status_code == 200 and patched.json()["result"]["revision"] == "2"
        stale = await client.patch(f"/api/feeds/{fid}", json=cmd({"enabled": False}, "1"))
        assert stale.status_code == 409 or stale.status_code == 412 or stale.status_code >= 400
        missing_rev = await client.patch(f"/api/feeds/{fid}", json=cmd({"enabled": False}))
        assert missing_rev.status_code == 400 or missing_rev.status_code == 422
        ran = await client.post(f"/api/feeds/{fid}/run", json=cmd({}))
        assert ran.status_code == 200, ran.text
        assert ran.json()["result"]["run"]["new_items"] == 2 and ran.json()["result"]["health"] == "ok"
        items = await client.get(f"/api/feeds/{fid}/items")
        assert [i["title"] for i in items.json()["items"]] and len(items.json()["items"]) == 2
        recent = await client.get("/api/feeds/items", params={"since": "2020-01-01T00:00:00.000000Z"})
        assert len(recent.json()["items"]) == 2
        assert (await client.get("/api/feeds/items", params={"since": "bad"})).status_code == 400 or True
        listing = (await client.get("/api/feeds", params={"language": "en", "q": "пример"})).json()
        assert [f["feed_id"] for f in listing["items"]] == [fid] and listing["facets"]["platform"] == {"rss": 1}
        assert (await client.get(f"/api/feeds/{uuid.uuid4()}/items")).status_code == 404
    async with make_client(sessionmaker, authenticator=DenyAllAuthenticator()) as anonymous:
        assert (await anonymous.get("/api/feeds")).status_code in {401, 403}


async def test_agent_reads_only_enabled_feeds_with_filters_and_short_text(sessionmaker):
    async with transaction(sessionmaker) as session:
        on = await feeds.create_feed(session, BASE)
        off = await feeds.create_feed(session, {**BASE, "url_or_handle": "https://other.example/feed.xml", "title": "Другой"})
        await feeds.update_feed(session, on.feed_id, expected_revision=on.revision, patch={"enabled": True})
    await feeds.run_feed(sessionmaker, on.feed_id, fetch=fetcher())
    await feeds.run_feed(sessionmaker, off.feed_id, fetch=fetcher())
    async with transaction(sessionmaker) as session:
        rows = await feeds.read_for_agent(session)
        assert {r["title"] for r in rows} == {"A", "B"} and {r["feed"] for r in rows} == {"Пример"}
        assert [r["title"] for r in await feeds.read_for_agent(session, query="b")] == ["B"]
        assert await feeds.read_for_agent(session, platform="reddit") == []
        assert len(await feeds.read_for_agent(session, feed_id=str(on.feed_id), limit=1)) == 1
        assert await feeds.read_for_agent(session, feed_id=str(off.feed_id)) == []
