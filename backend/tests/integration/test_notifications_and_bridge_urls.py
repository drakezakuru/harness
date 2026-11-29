from __future__ import annotations

import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator, FixedServiceAuthenticator

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=733)


async def test_bridge_url_listing_is_owner_only_and_filters_non_allowlisted_values(sessionmaker, monkeypatch):
    monkeypatch.setenv("SWARMDECK_BRIDGE_URLS", "http://127.0.0.1:12001/v1,https://example.test, http://127.0.0.1:12100")
    owner = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=owner), base_url="http://t") as client:
        response = await client.get("/api/bridge-urls")
        assert response.status_code == 200
        assert response.json()["data"]["items"] == ["http://127.0.0.1:12001/v1"]
        assert response.headers["cache-control"] == "no-store"
    other = create_app(sessionmaker, FixedServiceAuthenticator("test"))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=other), base_url="http://t") as client:
        assert (await client.get("/api/bridge-urls")).status_code == 403


async def test_notification_preferences_are_owner_only_revisioned_and_persisted(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        initial = await client.get("/api/settings/notifications")
        assert initial.status_code == 200
        settings = initial.json()["data"]
        assert settings["revision"] == "1" and settings["owner_utc_offset_minutes"] == 180
        command = {
            "schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": "1",
            "payload": {"quiet_start_utc_minute": 1140, "quiet_end_utc_minute": 300,
                        "owner_utc_offset_minutes": 180, "digest_enabled": True},
        }
        updated = await client.patch("/api/settings/notifications", json=command)
        assert updated.status_code == 200 and updated.json()["result"]["revision"] == "2"
        persisted = (await client.get("/api/settings/notifications")).json()["data"]
        assert persisted["quiet_start_utc_minute"] == 1140 and persisted["quiet_end_utc_minute"] == 300
        assert persisted["digest_enabled"] is True
        stale = await client.patch("/api/settings/notifications", json={**command, "command_id": str(uuid.uuid4()),
            "payload": {**command["payload"], "digest_enabled": False}})
        assert stale.status_code == 409 and stale.json()["error"]["code"] == "stale_revision"
