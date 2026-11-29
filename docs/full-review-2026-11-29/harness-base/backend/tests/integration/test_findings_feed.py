"""Единая лента находок: офферы, посты каналов и материалы сканеров в одном списке."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator, FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.services import findings_feed

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=0xF3)
DIGEST = "sha256:" + "0" * 64


async def _feed_item(
    sessionmaker, title: str, platform: str = "telegram", *,
    registry_id: uuid.UUID | None = None, published_at: datetime | None = None,
    body: str = "тело", url: str | None = None,
) -> uuid.UUID:
    feed_id = uuid.uuid4()
    item_id = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        await session.execute(
            text(
                "INSERT INTO info_feeds (id, platform, url_or_handle, title, telegram_registry_id) "
                "VALUES (:id, :p, :handle, 'Канал', :registry)"
            ),
            {"id": feed_id, "p": platform, "handle": f"@chan_{feed_id.hex}",
             "registry": registry_id},
        )
        await session.execute(
            text(
                "INSERT INTO feed_items (id, feed_id, external_id, title, body, published_at, url) "
                "VALUES (:i, :f, 'ext', :t, :body, :published, :url)"
            ),
            {"i": item_id, "f": feed_id, "t": title, "published": published_at,
             "body": body, "url": url},
        )
    return item_id


async def _offer(
    sessionmaker, service: str, amount: int, *, owner_id: uuid.UUID = OWNER,
) -> uuid.UUID:
    finding_id, identity_id, revision_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    async with transaction(sessionmaker) as session:
        await session.execute(
            text(
                "INSERT INTO offer_identities "
                "(offer_identity_id, service_id, offer_kind, plan_ref, campaign_ref, normalization_version) "
                "VALUES (:i, :s, 'llm', '', '', 1)"
            ),
            {"i": identity_id, "s": service},
        )
        await session.execute(
            text(
                "INSERT INTO offer_revisions "
                "(offer_revision_id, offer_identity_id, normalization_version, material_digest, terms, assessment) "
                "VALUES (:r, :i, 1, :d, CAST(:t AS jsonb), CAST(:a AS jsonb))"
            ),
            {
                "r": revision_id,
                "i": identity_id,
                "d": DIGEST,
                # реальная схема Amount: список объектов, а не словарь
                "t": '{"description": "описание", "amounts": [{"amount": "'
                + str(amount)
                + '", "unit": "usd", "period": "once"}], "canonical_url": "https://x"}',
                "a": '{"verdict": "worth"}',
            },
        )
        await session.execute(
            text(
                "INSERT INTO findings (finding_id, owner_id, offer_identity_id, offer_revision_id) "
                "VALUES (:f, :o, :i, :r)"
            ),
            {"f": finding_id, "o": owner_id, "i": identity_id, "r": revision_id},
        )
    return finding_id


async def test_feed_mixes_offers_and_channel_posts(sessionmaker):
    await _offer(sessionmaker, "svc-a", 125)
    await _feed_item(sessionmaker, "пост из канала")
    async with transaction(sessionmaker) as session:
        entries = await findings_feed.collect(session, owner_id=OWNER, limit=10)
    kinds = {entry.kind for entry in entries}
    assert "offer" in kinds and "feed" in kinds


async def test_offer_carries_amount_status_and_verdict(sessionmaker):
    await _offer(sessionmaker, "svc-b", 50)
    async with transaction(sessionmaker) as session:
        entries = await findings_feed.collect(session, owner_id=OWNER, limit=10, kinds=("offer",))
    offer = next(e for e in entries if e.kind == "offer")
    assert "$50" in offer.amount  # читаемая форма: «$50 разово»
    assert offer.status == "new"
    assert offer.verdict == "worth"
    assert offer.source_name == "svc-b"


async def test_kinds_filter_excludes_other_sources(sessionmaker):
    await _offer(sessionmaker, "svc-c", 5)
    await _feed_item(sessionmaker, "пост")
    async with transaction(sessionmaker) as session:
        only_feeds = await findings_feed.collect(
            session, owner_id=OWNER, limit=10, kinds=("feed",)
        )
    assert {e.kind for e in only_feeds} == {"feed"}


async def test_feed_is_sorted_newest_first(sessionmaker):
    await _offer(sessionmaker, "svc-old", 1)
    await _feed_item(sessionmaker, "свежий пост")
    async with transaction(sessionmaker) as session:
        entries = await findings_feed.collect(session, owner_id=OWNER, limit=10)
    stamps = [e.published_at for e in entries if e.published_at is not None]
    assert stamps == sorted(stamps, reverse=True)


async def test_counts_reports_each_source(sessionmaker):
    await _offer(sessionmaker, "svc-d", 10)
    await _feed_item(sessionmaker, "пост")
    async with transaction(sessionmaker) as session:
        totals = await findings_feed.counts(session, OWNER)
    assert totals["offer"] >= 1
    assert totals["feed"] >= 1
    assert set(totals) == {"offer", "feed", "source"}


async def test_limit_is_capped(sessionmaker):
    await _offer(sessionmaker, "svc-e", 1)
    async with transaction(sessionmaker) as session:
        entries = await findings_feed.collect(session, owner_id=OWNER, limit=10_000)
    assert len(entries) <= 600  # 200 на источник максимум


def test_amount_text_handles_real_structures():
    # реальная форма в БД: {"amount": "25", "unit": "usd"}
    assert findings_feed._amount_text([{"amount": "25", "unit": "usd"}]) == "25 USD"
    assert findings_feed._amount_text([{"amount": "50", "unit": "eur"}]) == "50 EUR"
    assert findings_feed._amount_text({"125": "USD"}) == "125 USD"
    assert findings_feed._amount_text(None) is None
    assert findings_feed._amount_text([]) is None


def test_amount_text_skips_token_limits():
    """Суммы в сотни тысяч — это лимиты токенов, а не деньги."""
    assert findings_feed._amount_text([{"amount": "300000", "unit": "usd"}]) is None


async def test_scanner_source_is_empty_because_metadata_missing(sessionmaker):
    """`source_items` хранит только ID — в ленте показывать нечего."""
    async with transaction(sessionmaker) as session:
        assert await findings_feed._sources(session, 10) == []

async def test_telegram_posts_appear_in_feed(sessionmaker):
    """Посты каналов лежат в `telegram_messages`, а не в `feed_items` — лента их видит."""
    source_id = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        await session.execute(
            text(
                "INSERT INTO telegram_registry (id, owner_id, kind, label, remote_id, enabled) "
                "VALUES (:i, :o, 'source', 'Тестовый канал', '@test', true)"
            ),
            {"i": source_id, "o": OWNER},
        )
        await session.execute(
            text(
                "INSERT INTO telegram_messages "
                "(id, source_id, remote_id, content_hash, body, metrics, published_at) "
                "VALUES (:i, :s, '42', 'h', :b, '{}'::jsonb, now())"
            ),
            {"i": uuid.uuid4(), "s": source_id, "b": "Заголовок поста\n\nтело поста"},
        )
    async with transaction(sessionmaker) as session:
        entries = await findings_feed.collect(session, owner_id=OWNER, limit=20, kinds=("feed",))
    post = next(e for e in entries if e.platform == "telegram")
    assert post.title == "Заголовок поста"
    assert post.source_name == "Тестовый канал"


def test_title_of_takes_first_non_empty_line():
    assert findings_feed._title_of("\n\nПервая строка\nвторая") == "Первая строка"
    assert findings_feed._title_of("") == "(без текста)"
    assert findings_feed._title_of("x" * 200).endswith("…")


async def _telegram(sessionmaker, owner_id, stamp):
    registry_id, message_id = uuid.uuid4(), uuid.uuid4()
    async with transaction(sessionmaker) as session:
        await session.execute(
            text("INSERT INTO telegram_registry (id, owner_id, kind, label, remote_id) "
                 "VALUES (:id, :owner, 'source', :label, '@shared_channel')"),
            {"id": registry_id, "owner": owner_id, "label": f"channel-{owner_id}"},
        )
        await session.execute(
            text("INSERT INTO telegram_messages "
                 "(id, source_id, remote_id, content_hash, body, metrics, published_at) "
                 "VALUES (:id, :source, '42', 'synthetic-hash', :body, '{}', :stamp)"),
            {"id": message_id, "source": registry_id, "body": f"post-{owner_id}", "stamp": stamp},
        )
    return registry_id, str(message_id)


async def _scanner(sessionmaker):
    item_id = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        await session.execute(
            text("INSERT INTO source_cursors (source_ref, source_type) VALUES ('github:public', 'web')")
        )
        await session.execute(
            text("INSERT INTO source_items "
                 "(item_id, source_ref, content_hash, fetched_at, title, url, excerpt) "
                 "VALUES (:id, 'github:public', :digest, now(), "
                 "'Public scanner result', 'https://example.com/public', 'public excerpt')"),
            {"id": item_id, "digest": DIGEST},
        )
    return str(item_id)


async def _two_owners(sessionmaker):
    owners = (uuid.uuid4(), uuid.uuid4())
    owned = {}
    for index, owner in enumerate(owners):
        stamp = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=index)
        registry, message = await _telegram(sessionmaker, owner, stamp)
        # The FK, not a platform-name guess, is the authority for linked feeds.
        linked = await _feed_item(
            sessionmaker, f"linked-{owner}", "rss", registry_id=registry, published_at=stamp,
        )
        offer = await _offer(sessionmaker, f"svc-{owner}", index + 1, owner_id=owner)
        owned[owner] = {"offer": {str(offer)}, "feed": {message, str(linked)}, "source": set()}
    return owners, owned


@pytest.mark.parametrize("order", ["new", "amount", "importance", "model"])
async def test_two_owner_rows_and_counts_preserve_shared_sources(sessionmaker, order):
    owners, owned = await _two_owners(sessionmaker)
    shared_feed = str(await _feed_item(sessionmaker, "Public RSS", "rss"))
    # Legacy unlinked Telegram feed entries have no owner in the current schema.
    legacy_feed = str(await _feed_item(sessionmaker, "Public legacy channel"))
    scanner = await _scanner(sessionmaker)
    for owner in (*owners, uuid.uuid4()):
        expected = owned.get(owner, {"offer": set(), "feed": set(), "source": set()})
        async with transaction(sessionmaker) as session:
            entries = await findings_feed.collect(session, owner_id=owner, order=order)
            totals = await findings_feed.counts(session, owner)
        by_kind = {kind: {e.entry_id for e in entries if e.kind == kind}
                   for kind in ("offer", "feed", "source")}
        assert by_kind == {
            "offer": expected["offer"],
            "feed": expected["feed"] | {shared_feed, legacy_feed},
            "source": {scanner},
        }
        assert totals == {kind: len(ids) for kind, ids in by_kind.items()}


@pytest.mark.parametrize("kinds", [("offer",), ("feed",), ("source",), ()])
async def test_owner_filter_precedes_limit_and_empty_cross_owner(sessionmaker, kinds):
    owners, owned = await _two_owners(sessionmaker)
    for owner in owners:
        async with transaction(sessionmaker) as session:
            entries = await findings_feed.collect(session, owner_id=owner, kinds=kinds, limit=1)
        expected = set().union(*(owned[owner][kind] for kind in kinds))
        # limit is per backing table; the newer foreign rows must not starve older own rows.
        assert {e.entry_id for e in entries} == expected
    async with transaction(sessionmaker) as session:
        stranger = uuid.uuid4()
        assert await findings_feed.collect(session, owner_id=stranger, kinds=kinds) == []
        assert await findings_feed.counts(session, stranger) == {"offer": 0, "feed": 0, "source": 0}


async def test_counts_use_each_owner_with_unequal_private_corpora(sessionmaker):
    owners, _ = await _two_owners(sessionmaker)
    await _telegram(sessionmaker, owners[1], datetime(2026, 1, 3, tzinfo=UTC))
    async with transaction(sessionmaker) as session:
        assert await findings_feed.counts(session, owners[0]) == {"offer": 1, "feed": 2, "source": 0}
        assert await findings_feed.counts(session, owners[1]) == {"offer": 1, "feed": 3, "source": 0}


async def test_http_feed_uses_authenticated_owner_for_rows_and_totals(sessionmaker):
    owners, owned = await _two_owners(sessionmaker)
    for owner in owners:
        app = create_app(sessionmaker, FixedOwnerAuthenticator(owner), feed_signing_key=b"f" * 32)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/findings/feed", params={"kinds": "feed", "limit": 1})
        assert response.status_code == 200
        data = response.json()["data"]
        assert {item["id"] for item in data["items"]} == owned[owner]["feed"]
        assert data["totals"] == {"offer": 1, "feed": 2, "source": 0}
    app = create_app(sessionmaker, DenyAllAuthenticator(), feed_signing_key=b"f" * 32)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/api/findings/feed")).status_code in {401, 403}


async def test_legacy_stored_feed_is_redacted_before_title_or_body_clipping(sessionmaker):
    canary = "sk-" + "Q" * 30
    title = "x " * 98 + canary
    await _feed_item(sessionmaker, title, "rss", body="x " * 298 + canary,
                     url="https://example.com/?api_key=" + canary)
    async with transaction(sessionmaker) as session:
        entries = await findings_feed.collect(session, owner_id=OWNER, kinds=("feed",))
    payload = entries[0].as_dict()
    assert canary not in str(payload)
    assert "sk-" not in payload["title"]
    assert "sk-" not in payload["body"]
    assert payload["url"] is None
    assert payload["title_truncated"] is True
    assert payload["body_truncated"] is True


@pytest.mark.parametrize("has_event_time", [True, False])
async def test_provenance_uses_origin_keys_and_actual_timestamp_basis(
    sessionmaker, owner_sessionmaker, has_event_time,
):
    import json

    stamp = datetime(2026, 1, 2, tzinfo=UTC)
    event = stamp if has_event_time else None
    registry, message = await _telegram(sessionmaker, OWNER, event)
    rss = await _feed_item(sessionmaker, "same label", "rss", published_at=event)
    offer = await _offer(sessionmaker, "synthetic-provenance-offer", 10)
    # Only synthetic database fixtures: source_ref is deliberately private and must
    # not become an identity, even hashed. Two origins may share display names.
    scanner = uuid.uuid4()
    secret = "sk-" + "q" * 30
    private_ref = "synthetic-private-ref/" + secret
    async with transaction(owner_sessionmaker) as session:
        feed_id = await session.scalar(text("SELECT feed_id FROM feed_items WHERE id=:id"), {"id": rss})
        await session.execute(text("UPDATE info_feeds SET title=:name WHERE id=:id"), {"name": secret, "id": feed_id})
        await session.execute(text("UPDATE telegram_registry SET label=:name, remote_id=:name WHERE id=:id"), {"name": secret, "id": registry})
        await session.execute(text("UPDATE telegram_messages SET observed_at=:stamp WHERE id=:id"), {"stamp": stamp + timedelta(days=1), "id": uuid.UUID(message)})
        await session.execute(text("INSERT INTO source_cursors (source_ref, source_type) VALUES (:ref, 'web')"), {"ref": private_ref})
        for item_id, title in [(scanner, "same label"), (uuid.uuid4(), None)]:
            await session.execute(text(
                "INSERT INTO source_items (item_id, source_ref, content_hash, fetched_at, published_at, title) "
                "VALUES (:id, :ref, :digest, :fetched, :published, :title)"
            ), {"id": item_id, "ref": private_ref, "digest": "sha256:" + item_id.hex * 2, "fetched": stamp + timedelta(days=1), "published": event, "title": title})

    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER), feed_signing_key=b"f" * 32)
    snapshots = []
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for limit, order in [(1, "new"), (200, "model"), (2, "importance")]:
            response = await client.get("/api/findings/feed", params={"limit": limit, "order": order})
            assert response.status_code == 200
            data = response.json()["data"]
            assert secret not in json.dumps(data) and private_ref not in json.dumps(data)
            snapshots.append({row["id"]: row for row in data["items"]})
            assert data["counts"] == {
                "corpus": {"offer": 1, "feed": 2, "source": 2},
                "eligible": None, "loaded": {"offer": 1, "feed": 2, "source": 1},
            }
            assert data["totals"] == data["counts"]["corpus"]
        # Kind filtering changes loaded counts, never the corpus semantics.
        filtered = (await client.get("/api/findings/feed", params={"kinds": "source"})).json()["data"]
        assert filtered["counts"]["loaded"] == {"offer": 0, "feed": 0, "source": 1}
        assert filtered["counts"]["corpus"] == data["counts"]["corpus"]

    expected = {
        str(rss): ("info_feed", str(feed_id), "event" if has_event_time else "unknown"),
        message: ("telegram_registry", str(registry), "event" if has_event_time else "ingested"),
        str(scanner): ("scanner", None, "event" if has_event_time else "ingested"),
        str(offer): ("offer", None, "created"),
    }
    for snapshot in snapshots:
        for item_id, (kind, origin, basis) in expected.items():
            row = snapshot[item_id]
            assert row["source_kind"] == kind
            assert row["source_id"] == origin
            assert row["source_identity_status"] == ("known" if origin else "unavailable")
            assert row["timestamp_basis"] == basis
        assert snapshot[str(rss)]["published_at"] == (stamp.isoformat() if has_event_time else None)
        assert snapshot[str(scanner)]["published_at"] == (stamp if has_event_time else stamp + timedelta(days=1)).isoformat()
        assert snapshot[message]["published_at"] == (stamp if has_event_time else stamp + timedelta(days=1)).isoformat()


async def test_origin_identity_survives_same_names_and_different_loaded_windows(sessionmaker):
    stamp = datetime(2026, 1, 1, tzinfo=UTC)
    first = await _feed_item(sessionmaker, "identical content", "rss", published_at=stamp)
    second = await _feed_item(sessionmaker, "identical content", "rss", published_at=stamp + timedelta(days=1))
    async with transaction(sessionmaker) as session:
        small = await findings_feed.collect(session, owner_id=OWNER, kinds=("feed",), limit=1)
        large = await findings_feed.collect(session, owner_id=OWNER, kinds=("feed",), limit=200)
    assert small[0].entry_id == str(second)
    by_id = {item.entry_id: item.as_dict() for item in large}
    assert small[0].as_dict()["source_id"] == by_id[str(second)]["source_id"]
    assert by_id[str(first)]["source_id"] != by_id[str(second)]["source_id"]
    assert by_id[str(first)]["source_name"] == by_id[str(second)]["source_name"]
