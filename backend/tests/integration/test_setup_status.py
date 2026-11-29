"""Чек-лист первого запуска: пустая система — всё «не сделано», после шагов пункты закрываются (PostgreSQL)."""

import uuid

import httpx
import pytest
from test_verification import connect, stack  # noqa: F401

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.services import official_domains, profiles

pytestmark = pytest.mark.pg


async def test_the_checklist_reflects_what_is_configured(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.UUID(int=71)))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        empty = {i["key"]: i["done"] for i in (await client.get("/api/setup")).json()["items"]}
        assert empty == {"ready": False, "key": False, "model": False, "live": False, "search": False, "official": False, "profile": False}
        async with transaction(sessionmaker) as session:
            await official_domains.set_official(session, "acme.example", official=True)
            await profiles.create_profile(session, {"name": "LLM", "categories": ["llm"], "schedule": None})
        part = {i["key"]: i["done"] for i in (await client.get("/api/setup")).json()["items"]}
        assert part["official"] and part["profile"] and not part["key"] and not part["search"]


async def test_a_connected_source_closes_the_key_and_model_items_but_not_the_live_check(stack):  # noqa: F811
    client, _ = stack
    await connect(client)
    done = {i["key"]: i["done"] for i in (await client.get("/api/setup")).json()["items"]}
    assert done["key"] and done["model"] and not done["live"]  # связь не проверена — честно «не проверен»
