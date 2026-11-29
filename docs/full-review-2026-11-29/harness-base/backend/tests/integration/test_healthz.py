"""`/healthz`: без входа, без подробностей; 200 при живой базе, 503 при недоступной."""

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import DenyAllAuthenticator

pytestmark = pytest.mark.pg


async def test_it_answers_without_authentication_and_without_details(sessionmaker):
    app = create_app(sessionmaker, DenyAllAuthenticator())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        response = await client.get("/healthz")
    assert response.status_code == 200 and response.json() == {"status": "ok"}
    assert response.headers["cache-control"] == "no-store"


async def test_a_dead_database_gives_a_bare_503(sessionmaker):
    class Broken:
        def __call__(self):
            raise ConnectionError("пароль=секрет-базы")

    app = create_app(Broken(), DenyAllAuthenticator())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        response = await client.get("/healthz")
    assert response.status_code == 503 and response.json() == {"status": "unavailable"} and "секрет" not in response.text
