"""C13: разведчик репозиториев: разбор ответа GitHub, дедупликация, решения владельца, ручной запуск (PostgreSQL)."""

import json
import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.gateway.safe_fetch import FetchResult
from swarmdeck.services import scout

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=82)


def repo(name, stars=50, **kw):
    return {"full_name": name, "html_url": f"https://github.com/{name}", "description": "prompts", "stargazers_count": stars,
            "pushed_at": "2026-10-01T10:00:00Z", "fork": False, "archived": False, **kw}


def fetcher(items, status=200):
    calls = []

    async def fetch(url, headers):
        calls.append(url)
        return FetchResult(url=url, status=status, content_type="application/json", body=json.dumps({"items": items}).encode(), redirects=(), limitations=())

    fetch.calls = calls
    return fetch


def test_parse_drops_forks_archived_foreign_hosts_and_garbage():
    body = json.dumps({"items": [repo("a/b"), repo("c/d", fork=True), repo("e/f", archived=True), {**repo("g/h"), "html_url": "https://evil.example/g/h"}, "junk", {"full_name": 1}]}).encode()
    assert [r["full_name"] for r in scout.parse_repos(body)] == ["a/b"]
    assert scout.parse_repos(b"not json") == [] and scout.parse_repos(b'{"items": 5}') == []


async def test_run_adds_new_once_filters_low_stars_and_keeps_owner_decisions(sessionmaker):
    fetch = fetcher([repo("good/one", 120), repo("tiny/two", 3)])
    async with transaction(sessionmaker) as s:
        first = await scout.run_scout(s, fetch)
    assert first == {"seen": 6, "added": 1, "failed": 0} and len(fetch.calls) == 3 and all(u.startswith("https://api.github.com/") for u in fetch.calls)
    async with transaction(sessionmaker) as s:
        (cand,) = await scout.list_candidates(s)
        assert cand["status"] == "new" and cand["full_name"] == "good/one"
        await scout.decide(s, uuid.UUID(cand["candidate_id"]), "ignored")
    async with transaction(sessionmaker) as s:
        again = await scout.run_scout(s, fetch)
        assert again["added"] == 0
        assert (await scout.list_candidates(s))[0]["status"] == "ignored"  # решение владельца не сбрасывается


async def test_failures_are_counted_not_raised(sessionmaker):
    async with transaction(sessionmaker) as s:
        assert (await scout.run_scout(s, fetcher([], status=403)))["failed"] == 3

    async def boom(url, headers):
        raise OSError("net")

    async with transaction(sessionmaker) as s:
        assert (await scout.run_scout(s, boom))["failed"] == 3


async def test_http_run_list_decide(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.state.scout_fetch = fetcher([repo("x/y", 99)])
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.post("/api/v1/royal/scout/run")).json()["added"] == 1
        item = (await c.get("/api/v1/royal/scout", params={"status": "new"})).json()["items"][0]
        assert (await c.get("/api/v1/royal/scout", params={"status": "bogus"})).status_code == 422
        accepted = (await c.post(f"/api/v1/royal/scout/{item['candidate_id']}/decide", json={"status": "accepted"})).json()
        assert accepted["status"] == "accepted"
        assert (await c.post(f"/api/v1/royal/scout/{item['candidate_id']}/decide", json={"status": "new"})).status_code == 422
        assert (await c.get("/api/v1/royal/scout", params={"status": "new"})).json()["items"] == []


async def test_conductor_settings_choose_model_and_fallbacks(sessionmaker):
    import json as _json

    from swarmdeck.services import conductor_bridge

    async def models():
        return ["a-model", "b-model"]

    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    app.state.conductor_info = {"url": "http://127.0.0.1:12040/v1", "default_model": "env-model", "models": models}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        got = (await c.get("/api/v1/royal/conductor")).json()
        assert got["configured"] and got["model"] is None and got["available"] == []
        assert got["inventory_status"] == "unavailable"  # config GET does not query the provider
        assert (await c.put("/api/v1/royal/conductor", json={"model": "a-model", "fallbacks": ["b-model", "b-model"]})).json() == {"model": "a-model", "fallbacks": ["b-model"]}
        assert (await c.put("/api/v1/royal/conductor", json={"model": "bad model!", "fallbacks": []})).status_code == 422
        assert (await c.put("/api/v1/royal/conductor", json={"model": "a", "fallbacks": ["x"] * 6})).status_code == 422
    seen = []

    async def fake_post(self, url, json=None, headers=None):  # noqa: A002
        seen.append(json["model"])
        if json["model"] == "a-model":
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]}, request=httpx.Request("POST", url))

    import pytest as _pytest

    with _pytest.MonkeyPatch.context() as mp:
        mp.setattr(httpx.AsyncClient, "post", fake_post)
        chat = conductor_bridge.bridge_chat("http://127.0.0.1:12040/v1", "env-model", loader=conductor_bridge.settings_loader(sessionmaker))
        assert await chat([{"role": "user", "content": "hi"}]) == "ok"
    assert seen == ["a-model", "b-model"]  # выбранная модель первой, при сбое — запасная
    assert _json.dumps(seen)
