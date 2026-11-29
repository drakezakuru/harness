"""Владельческие маршруты Telegram: неизвестные id и предпросмотр инфраструктуры доходят до сервиса и отвечают ошибкой, не 500."""

import uuid

import httpx
import pytest
from test_telegram_http import OwnerAuth
from test_telegram_http_flow import route

from swarmdeck.api.app import create_app

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def http(sessionmaker):
    app = create_app(sessionmaker, OwnerAuth())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        yield client


async def test_unknown_references_are_refused_by_effect_previews(http):
    unknown = str(uuid.uuid4())
    attach = await http.post("/api/telegram/attachments", json={"bot_id": unknown, "target_id": unknown, "artifact_id": unknown})
    forward = await http.post("/api/telegram/forwards", json={"bot_id": unknown, "target_id": unknown, "source_id": unknown, "message_ids": [1]})
    reconcile = await http.post(
        f"/api/telegram/queue/{unknown}/reconcile",
        json={"expected_revision": 1, "outcome": "not_sent", "evidence_artifact_id": unknown, "notes": "нет"},
    )
    confirm = await http.post(f"/api/telegram/queue/{unknown}/confirm", json={"expected_revision": 1, "approval_id": unknown})
    for reply in (attach, forward, reconcile, confirm):
        assert 400 <= reply.status_code < 500, reply.text


async def test_infrastructure_preview_rejects_unknown_route_and_returns_a_preview_for_a_known_one(http):
    bot, target = await route(http)
    unknown = await http.post(
        "/api/telegram/infrastructure/preview",
        json={"bot_id": str(uuid.uuid4()), "target_id": target["id"], "action": "setChatTitle", "parameters": {"title": "Т"}},
    )
    assert 400 <= unknown.status_code < 500
    reply = await http.post(
        "/api/telegram/infrastructure/preview",
        json={"bot_id": bot["id"], "target_id": target["id"], "action": "createForumTopic", "parameters": {"name": "Находки"}},
    )
    assert reply.status_code == 200, reply.text
    effect = reply.json()["data"]
    assert effect["state"] == "preview" and effect["payload"]["method"] == "createForumTopic" and effect["approval_id"]
