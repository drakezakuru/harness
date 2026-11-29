"""Конвейер авто-claim, пул прокси и расходников, хранение ETag/Last-Modified в БД и угол конкурента в постах (PostgreSQL)."""

import socket
import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.gateway.safe_fetch import FetchResult
from swarmdeck.services import claim_pipeline, feeds, findings

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=91)


async def _seed_finding(sessionmaker) -> uuid.UUID:
    async with transaction(sessionmaker) as s:
        from swarmdeck.services import tasks

        t = await tasks.create_task(s, goal="find", created_by=OWNER, role="finder")
        res = await findings.ingest_finding(
            s,
            owner_id=OWNER,
            task_id=t.task_id,
            draft={
                "profile_ref": str(uuid.uuid4()),
                "evidence_ids": [],
                "is_referral": False,
                "credentials_in_post": False,
                "terms": {
                    "service_id": "acme-cloud",
                    "service_name": "Acme Cloud",
                    "offer_kind": "llm",
                    "canonical_url": "https://acme.example.com/promo",
                    "description": "$100 free credits for new signups",
                    "amounts": [{"amount": "100", "unit": "usd", "period": "once"}],
                    "card_requirement": "none",
                },
            },
        )
        assert res.finding is not None
        return uuid.UUID(res.finding.finding_id)


async def test_proxy_pool_consumables_and_auto_claim_pipeline(sessionmaker, monkeypatch):
    monkeypatch.setattr(
        claim_pipeline.socket,
        "getaddrinfo",
        lambda host, port, *_a, **_kw: [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("93.184.216.34", port))],
    )
    fid = await _seed_finding(sessionmaker)
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))

    async def fake_probe(host: str, port: int, timeout_seconds: float = 3.0) -> int | None:
        return 42 if host == "proxy1.example.com" else None

    app.state.proxy_prober = fake_probe

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        p1 = await c.post("/api/v1/royal/proxies", json={"label": "US-1", "endpoint": "proxy1.example.com:8080", "protocol": "http", "country": "US"})
        assert p1.status_code == 200 and p1.json()["health"] == "unknown"
        p2 = await c.post("/api/v1/royal/proxies", json={"label": "Dead-1", "endpoint": "dead.example.com:8080", "protocol": "socks5"})
        assert p2.status_code == 200
        # Локальные/приватные адреса и user:pass@ отклоняются
        for bad in ("127.0.0.1:8080", "10.0.0.1:1080", "user:pass@proxy.example.com:8080"):
            assert (await c.post("/api/v1/royal/proxies", json={"label": "bad", "endpoint": bad})).status_code == 422

        # 3 проверки подряд помечают мёртвый прокси как dead
        for _ in range(3):
            pr = await c.post("/api/v1/royal/proxies/probe")
            assert pr.status_code == 200
        plist = {x["label"]: x for x in (await c.get("/api/v1/royal/proxies")).json()["items"]}
        assert plist["US-1"]["health"] == "ok" and plist["US-1"]["latency_ms"] == 42
        assert plist["Dead-1"]["health"] == "dead"

        # Добавляем расходник (почта)
        cons = await c.post("/api/v1/royal/consumables", json={"kind": "email", "label": "Box 1", "identifier": "bot1@example.org", "max_uses": 1})
        assert cons.status_code == 200 and cons.json()["status"] == "ready"

        # Запускаем авто-claim для находки
        cl = await c.post(f"/api/v1/royal/findings/{fid}/claim")
        assert cl.status_code == 200
        data = cl.json()
        assert data["state"] == "submitted" and data["route"] == "auto"
        assert data["proxy_id"] == plist["US-1"]["proxy_id"]
        assert data["consumable_id"] == cons.json()["consumable_id"]
        assert data["task_id"] is not None

        # Повторный вызов идемпотентен и не создаёт вторую задачу
        cl2 = await c.post(f"/api/v1/royal/findings/{fid}/claim")
        assert cl2.json()["claim_id"] == data["claim_id"] and cl2.json()["task_id"] == data["task_id"]

        # Расходник с max_uses=1 перешёл в exhausted
        clist = (await c.get("/api/v1/royal/consumables")).json()["items"]
        assert clist[0]["uses"] == 1 and clist[0]["status"] == "exhausted"


async def test_feed_etag_and_last_modified_persisted_in_db(sessionmaker):
    seen_headers: list[dict[str, str]] = []
    rss_xml = b'<?xml version="1.0"?><rss version="2.0"><channel><item><guid>g1</guid><title>Free API Promo</title><description>Get $50 free</description></item></channel></rss>'

    async def fake_fetch(url: str, headers):
        seen_headers.append(dict(headers))
        if headers.get("If-None-Match") == '"v1"':
            return FetchResult(url=url, status=304, content_type="application/rss+xml", body=b"", redirects=(), limitations=(), etag='"v1"', last_modified="Wed, 15 Oct 2026 10:00:00 GMT")
        return FetchResult(url=url, status=200, content_type="application/rss+xml", body=rss_xml, redirects=(), limitations=(), etag='"v1"', last_modified="Wed, 15 Oct 2026 10:00:00 GMT")

    async with transaction(sessionmaker) as s:
        feed = await feeds.create_feed(s, {"platform": "rss", "url_or_handle": "https://blog.example.com/feed.xml", "title": "Blog", "enabled": True})

    # Очистим in-memory кэш, чтобы убедиться, что второй обход читает ETag именно из БД
    from swarmdeck.services import feed_readers
    feed_readers._VALIDATORS.clear()
    rep1 = await feeds.run_feed(sessionmaker, feed.feed_id, fetch=fake_fetch)
    assert rep1.status == "ok" and rep1.new_items == 1

    feed_readers._VALIDATORS.clear()
    rep2 = await feeds.run_feed(sessionmaker, feed.feed_id, fetch=fake_fetch)
    assert rep2.status == "ok" and rep2.note == "не изменилось с прошлого обхода"
    assert seen_headers[-1].get("If-None-Match") == '"v1"'
    assert seen_headers[-1].get("If-Modified-Since") == "Wed, 15 Oct 2026 10:00:00 GMT"

    # Проверим авторазбор угла конкурента по собранной записи
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        sw = await c.post("/api/posts/angle-sweep", json={"limit": 2})
        assert sw.status_code == 200 and sw.json()["data"]["created"] == 1
        ang = await c.post("/api/posts/angle", json={"competitor": "aitracker", "remote_id": "99", "body": "New model released today with free tier"})
        assert ang.status_code == 201 and ang.json()["data"]["source"] == "competitor"


async def test_offer_evaluator_skips_fraud_offer_before_browser(sessionmaker):
    """Оценщик ценности: оффер с генерацией карты отсекается до браузера — попытка skipped, задачи нет."""
    async with transaction(sessionmaker) as s:
        from swarmdeck.services import tasks

        t = await tasks.create_task(s, goal="find", created_by=OWNER, role="finder")
        res = await findings.ingest_finding(
            s,
            owner_id=OWNER,
            task_id=t.task_id,
            draft={
                "profile_ref": str(uuid.uuid4()),
                "evidence_ids": [],
                "is_referral": False,
                "credentials_in_post": False,
                "terms": {
                    "service_id": "shady-bucks",
                    "service_name": "Shady Bucks",
                    "offer_kind": "llm",
                    "canonical_url": "https://shady.example.com/promo",
                    "description": "$500 credits: сгенерируй карту на chkr.cc, карты хавает",
                    "amounts": [{"amount": "500", "unit": "usd", "period": "once"}],
                    "card_requirement": "none",
                },
            },
        )
        fid = uuid.UUID(res.finding.finding_id)
        view = await claim_pipeline.execute_claim(s, OWNER, fid)
        assert view["state"] == "skipped"
        assert view["task_id"] is None
        assert any("мошенничество" in r or "платёжн" in r for r in view["reasons"])


async def test_offer_evaluator_passes_clean_offer_to_browser(sessionmaker):
    """Чистый оффер без карты проходит оценщик и ставит браузерную задачу (с параметром оценки)."""
    fid = await _seed_finding(sessionmaker)
    async with transaction(sessionmaker) as s:
        view = await claim_pipeline.execute_claim(s, OWNER, fid)
        assert view["state"] == "submitted" and view["task_id"] is not None
        from swarmdeck.core.models.core import Task

        task = await s.get(Task, uuid.UUID(view["task_id"]))
        assert task.params["offer_assessment"]["verdict"] in ("worth", "needs_owner")
        assert "Оценка оффера:" in task.goal
