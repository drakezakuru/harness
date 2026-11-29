import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator, FixedServiceAuthenticator
from swarmdeck.services import service_registry

pytestmark = pytest.mark.pg


async def test_the_services_screen_is_owner_only_and_reports_each_entry(sessionmaker, monkeypatch):
    seen = []

    async def fake_probe_all(entries, **kw):
        seen.extend(e.name for e in entries)
        return [{"name": e.name, "title": e.title, "state": "ok", "latency_ms": 3, "details": {}} for e in entries]

    monkeypatch.setattr(service_registry, "probe_all", fake_probe_all)
    entries = service_registry.parse_registry([{"name": "a", "title": "A", "health_url": "http://127.0.0.1:1/health"}])
    app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.UUID(int=5)), service_registry=entries)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        shown = await client.get("/api/services")
        assert shown.status_code == 200 and shown.headers["cache-control"] == "no-store"
        assert shown.json()["configured"] is True and [i["name"] for i in shown.json()["items"]] == ["a"] and seen == ["a"]
    empty = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.UUID(int=5)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=empty), base_url="http://t") as client:
        assert (await client.get("/api/services")).json() == {"schema_version": "0.2", "configured": False, "items": []}
    other = create_app(sessionmaker, FixedServiceAuthenticator("test"), service_registry=entries)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=other), base_url="http://t") as client:
        assert (await client.get("/api/services")).status_code == 403
