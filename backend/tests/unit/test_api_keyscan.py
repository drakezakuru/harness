"""Маршрут /api/keyscan/findings: только владелец, лимит окна, поля ответа (без sha256), отсутствие файла — не ошибка."""

import json
import uuid

import httpx
from fastapi import FastAPI

from swarmdeck.api.app import error_response
from swarmdeck.api.auth import AuthContext, PrincipalKind
from swarmdeck.api.routes import keyscan
from swarmdeck.api.routes.keyscan import authenticate  # зависимость маршрута (общая со всем API)
from swarmdeck.wire.errors import SwarmError


def owner_ctx():
    return AuthContext(principal_id=uuid.uuid4(), principal_kind=PrincipalKind.owner, owner_id=uuid.uuid4())


def agent_ctx():
    return AuthContext(principal_id=uuid.uuid4(), principal_kind=PrincipalKind.service)


def app_for(auth):
    app = FastAPI()
    app.include_router(keyscan.router)
    app.add_exception_handler(SwarmError, error_response)  # тот же маппинг кодов Wire → HTTP, что у боевого приложения
    app.dependency_overrides[authenticate] = lambda: auth
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_owner_gets_masked_findings_without_fingerprints(tmp_path, monkeypatch):
    findings = tmp_path / "findings.jsonl"
    rows = [
        {"ts": "2026-10-18T01:00:00Z", "provider": "groq", "masked": "gsk_12…3456", "sha256": "a" * 64,
         "valid": "dead", "source": "github: https://github.com/o/r/blob/HEAD/.env"},
        {"ts": "2026-10-18T02:00:00Z", "provider": "xai", "masked": "xai-12…wxyz", "sha256": "b" * 64,
         "valid": "live", "source": "grep.app: https://github.com/a/b"},
    ]
    findings.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    monkeypatch.setattr(keyscan.keyscan_view, "FINDINGS_PATH", str(findings))
    async with app_for(owner_ctx()) as client:
        response = await client.get("/api/keyscan/findings")
    assert response.status_code == 200
    data = response.json()
    assert data["configured"] is True and data["window"] == 2
    assert data["items"][0]["provider"] == "xai"  # новые первыми
    assert [r["provider"] for r in data["usable"]] == ["xai"]
    assert data["totals"] == {"dead": 1, "live": 1}
    assert "sha256" not in json.dumps(data) and "a" * 64 not in json.dumps(data)
    assert response.headers["Cache-Control"] == "no-store"


async def test_agent_is_forbidden_and_limit_is_bounded(tmp_path, monkeypatch):
    monkeypatch.setattr(keyscan.keyscan_view, "FINDINGS_PATH", str(tmp_path / "нет.jsonl"))
    async with app_for(agent_ctx()) as client:
        assert (await client.get("/api/keyscan/findings")).status_code == 403
    async with app_for(owner_ctx()) as client:
        ok = await client.get("/api/keyscan/findings", params={"limit": 10**9})
        assert ok.status_code == 200 and ok.json()["configured"] is False
        bad = await client.get("/api/keyscan/findings", params={"limit": -5})
        assert bad.status_code == 200  # зажато в [1, 200], а не 500
