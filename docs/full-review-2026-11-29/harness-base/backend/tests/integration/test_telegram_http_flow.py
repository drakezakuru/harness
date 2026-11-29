"""Владелец ведёт пост по HTTP: реестр → черновик → правка и история → ревью → предпросмотр → согласие → очередь → отмена; расписание."""

import uuid

import httpx
import pytest
from test_telegram_http import OwnerAuth
from test_telegram_integration import BODY, SIGNATURE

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


async def create(http, path, payload, status=200):
    response = await http.post(path, json=payload)
    assert response.status_code == status, response.text
    return response.json().get("data", response.json())


async def route(http):
    bot = await create(http, "/api/telegram/registry", {"kind": "bot", "label": "Редактор"})
    target = await create(http, "/api/telegram/registry", {"kind": "entity", "label": "Канал", "parent_id": bot["id"], "remote_id": "-100123456"})
    return bot, target


def draft_payload(bot, target, text=BODY):
    return {"bot_id": bot["id"], "target_id": target["id"], "text": text, "rubric": "#находка", "signature": SIGNATURE}


async def test_a_post_goes_from_draft_to_a_cancelled_queue_entry_and_every_step_leaves_a_trace(http):
    bot, target = await route(http)
    draft = await create(http, "/api/telegram/drafts", draft_payload(bot, target))
    edited = await http.patch(f"/api/telegram/drafts/{draft['id']}", json={"expected_revision": draft["revision"], "text": BODY.replace("Данные получены", "Данные (уточнены) получены", 1)})
    assert edited.status_code == 200 and edited.json()["data"]["revision"] == draft["revision"] + 1
    history = (await http.get(f"/api/telegram/drafts/{draft['id']}/history")).json()
    assert [v["revision"] for v in history["versions"]] == [1, 2] and history["reviews"] == []
    revision = edited.json()["data"]["revision"]
    reviewed = await create(http, f"/api/telegram/drafts/{draft['id']}/review", {"expected_revision": revision, "verdict": "accepted", "notes": "Факты проверены"})
    assert reviewed["status"] == "accepted"
    assert len((await http.get(f"/api/telegram/drafts/{draft['id']}/history")).json()["reviews"]) == 1
    effect = await create(http, f"/api/telegram/drafts/{draft['id']}/preview", {"expected_revision": revision})
    assert effect["state"] == "preview" and effect["approval_id"]
    fetched = (await http.get(f"/api/telegram/queue/{effect['id']}")).json()["data"]
    assert fetched["id"] == effect["id"] and fetched["payload"]["method"] == "sendMessage"
    cancelled = await create(http, f"/api/telegram/queue/{effect['id']}/cancel", {"expected_revision": effect["revision"]})
    assert cancelled["state"] == "cancelled"
    again = await http.post(f"/api/telegram/queue/{effect['id']}/cancel", json={"expected_revision": cancelled["revision"]})
    assert again.status_code == 409  # отменённое второй раз не отменяется
    assert (await http.get(f"/api/telegram/queue/{uuid.uuid4()}")).status_code == 404


async def test_a_stale_revision_an_unreviewed_draft_and_a_foreign_id_are_refused(http):
    bot, target = await route(http)
    draft = await create(http, "/api/telegram/drafts", draft_payload(bot, target))
    stale = await http.patch(f"/api/telegram/drafts/{draft['id']}", json={"expected_revision": 99, "text": "x"})
    assert stale.status_code == 409
    unreviewed = await http.post(f"/api/telegram/drafts/{draft['id']}/preview", json={"expected_revision": draft["revision"]})
    assert unreviewed.status_code >= 400  # без принятого ревью предпросмотр публикации не строится
    for path in (f"/api/telegram/drafts/{uuid.uuid4()}/history", f"/api/telegram/queue/{uuid.uuid4()}"):
        assert (await http.get(path)).status_code == 404
    bad = await http.post("/api/telegram/drafts", json={**draft_payload(bot, target), "text": ""})
    assert bad.status_code == 422


async def test_assignments_schedules_and_infrastructure_previews_validate_their_input(http):
    bot, target = await route(http)
    schedule_input = {"kind": "draft", "subject_id": target["id"], "interval_seconds": 3600}
    first = await create(http, "/api/telegram/schedules", schedule_input)
    again = await create(http, "/api/telegram/schedules", schedule_input)
    assert again["id"] == first["id"] and first["enabled"] is False  # расписание создаётся выключенным
    for bad in ({**schedule_input, "interval_seconds": 5}, {**schedule_input, "kind": "watch"}, {**schedule_input, "enabled": True}):
        assert (await http.post("/api/telegram/schedules", json=bad)).status_code in (409, 422)
    foreign = await http.post("/api/telegram/assignments", json={"task_id": str(uuid.uuid4()), "bot_id": bot["id"], "targets": [target["id"]], "actions": ["draft"]})
    assert foreign.status_code >= 400  # задача не принадлежит владельцу или не запущена
    revoke = await http.post(f"/api/telegram/assignments/{uuid.uuid4()}/revoke", json={"expected_revision": 1})
    assert revoke.status_code == 404
