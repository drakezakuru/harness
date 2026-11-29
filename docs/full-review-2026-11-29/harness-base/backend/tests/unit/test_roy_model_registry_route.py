"""`GET /api/roy/model-registry`: ссылки моделей для панели без цен, ключей и upstream-id."""

import json
import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator, FixedOwnerAuthenticator


@pytest.fixture
def registry(tmp_path, monkeypatch):
    path = tmp_path / "models.json"
    path.write_text(json.dumps({"version": 1, "default": "zb/sonnet-5.5", "providers": {
        "zb": {"apiKey": "СЕКРЕТ-МОСТА", "baseURL": "http://127.0.0.1:1/v1", "models": {
            "sonnet-5.5": {"name": "n", "id": "openrouter/anthropic/claude-sonnet-5.5", "price": [2, 10]}, "free": {"name": "f"}}}}}))
    monkeypatch.setenv("ROY_MODELS_FILE", str(path))
    return path


async def call(authenticator):
    app = create_app(None, authenticator)  # sessionmaker не нужен: маршрут БД не трогает
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        return await client.get("/api/roy/model-registry")


async def test_owner_gets_refs_default_and_price_flags_only(registry):
    response = await call(FixedOwnerAuthenticator(uuid.uuid4()))
    assert response.status_code == 200
    body = response.json()
    assert body["available"] is True and body["default"] == "zb/sonnet-5.5"
    assert body["models"] == [{"ref": "zb/sonnet-5.5", "priced": True}, {"ref": "zb/free", "priced": False}]
    for secret in ("СЕКРЕТ-МОСТА", "127.0.0.1", "claude-sonnet", "[2, 10]", "\"price\""):
        assert secret not in response.text


async def test_missing_registry_is_reported_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("ROY_MODELS_FILE", str(tmp_path / "нет.json"))
    body = (await call(FixedOwnerAuthenticator(uuid.uuid4()))).json()
    assert body == {"schema_version": "0.2", "available": False, "default": None, "models": []}


async def test_anonymous_is_refused(registry):
    assert (await call(DenyAllAuthenticator())).status_code == 401
