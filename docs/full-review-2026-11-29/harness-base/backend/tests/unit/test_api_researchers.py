"""Маршрут /api/researchers/finds: только владелец, маска, лимит, отсутствие файла — не ошибка."""

import json
import uuid

import httpx
from fastapi import FastAPI

from swarmdeck.api.app import error_response
from swarmdeck.api.auth import AuthContext, PrincipalKind
from swarmdeck.api.routes import researchers
from swarmdeck.api.routes.researchers import authenticate
from swarmdeck.wire.errors import SwarmError


def owner_ctx():
    return AuthContext(principal_id=uuid.uuid4(), principal_kind=PrincipalKind.owner, owner_id=uuid.uuid4())


def agent_ctx():
    return AuthContext(principal_id=uuid.uuid4(), principal_kind=PrincipalKind.service)


def app_for(auth):
    app = FastAPI()
    app.include_router(researchers.router)
    app.add_exception_handler(SwarmError, error_response)
    app.dependency_overrides[authenticate] = lambda: auth
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def row(title, found_at, excerpt="no secret", credentials=False):
    return {
        "id": f"id-{title}",
        "source_type": "telegram",
        "source_id": "srv",
        "url": "https://example.test/p",
        "title": title,
        "what_free": "10$",
        "gate": "none",
        "value_guess": "medium",
        "excerpt": excerpt,
        "credentials_in_post": credentials,
        "found_at": found_at,
        "collector": "telegram/collect.py",
    }


async def test_owner_gets_masked_findings(tmp_path, monkeypatch):
    target = tmp_path / "all-finds.jsonl"
    target.write_text(
        json.dumps(row("Old", "2026-11-01T00:00:00Z")) + "\n"
        + json.dumps(row("New", "2026-11-02T00:00:00Z", excerpt="sk-abcdefghijklmnopqrstuvwx", credentials=True)) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    async with app_for(owner_ctx()) as client:
        response = await client.get("/api/researchers/finds")
    assert response.status_code == 200
    data = response.json()
    assert data["configured"] is True and data["total"] == 2
    assert [item["title"] for item in data["items"]] == ["New", "Old"]
    assert "sk-abcdefghijklmnop" not in json.dumps(data)
    assert data["items"][0]["credentials_in_post"] is True
    assert response.headers["Cache-Control"] == "no-store"


async def test_agent_is_forbidden_and_limit_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(tmp_path / "нет.jsonl"))
    async with app_for(agent_ctx()) as client:
        assert (await client.get("/api/researchers/finds")).status_code == 403
    async with app_for(owner_ctx()) as client:
        ok = await client.get("/api/researchers/finds", params={"limit": 10**9})
        assert ok.status_code == 200 and ok.json()["configured"] is False
        bad = await client.get("/api/researchers/finds", params={"limit": -5})
        assert bad.status_code == 200


async def test_summary_route(tmp_path, monkeypatch):
    target = tmp_path / "all-finds.jsonl"
    target.write_text(json.dumps(row("One", "2026-11-01T00:00:00Z")) + "\n", encoding="utf-8")
    monkeypatch.setenv("SWARMDECK_PARSERS_FINDS", str(target))
    async with app_for(owner_ctx()) as client:
        response = await client.get("/api/researchers/summary")
    assert response.status_code == 200
    assert response.json()["by_source"] == {"telegram": 1}
