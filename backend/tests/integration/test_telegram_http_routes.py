"""Маршруты Telegram, не покрытые потоком черновика: зависимости воркеров, неизвестные id, правка реестра, аналитика."""

import uuid
from types import SimpleNamespace

import httpx
import pytest
from test_telegram_http import OwnerAuth
from test_telegram_http_flow import route

from swarmdeck.api.app import create_app
from swarmdeck.wire.errors import ErrorCode

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def app(sessionmaker):
    return create_app(sessionmaker, OwnerAuth())


@pytest.fixture
async def http(app):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        yield client


async def test_worker_backed_routes_are_dependency_unavailable_without_workers(http):
    for path, body in (
        (f"/api/telegram/media/{uuid.uuid4()}/run", None),
        (f"/api/telegram/sources/{uuid.uuid4()}/collect", None),
        (f"/api/telegram/accounts/{uuid.uuid4()}/discover", {"query": "халява"}),
    ):
        reply = await http.post(path, json=body) if body else await http.post(path)
        assert reply.status_code == 503 and reply.json()["error"]["code"] == ErrorCode.dependency_unavailable.value


async def test_discover_validates_query_before_touching_the_worker(http):
    for body in ({}, {"query": ""}, {"query": "x" * 201}):
        assert (await http.post(f"/api/telegram/accounts/{uuid.uuid4()}/discover", json=body)).status_code == 422


async def test_collect_discover_and_media_run_pass_owner_and_ids_to_workers(app, http):
    calls = []

    class Ingestion:
        async def collect(self, owner, source_id):
            calls.append(("collect", source_id))
            return {"fetched": 3}

        async def discover(self, owner, account_id, query):
            calls.append(("discover", account_id, query))
            return {"found": ["@канал"]}

    class MediaWorker:
        async def run_job(self, owner, job_id):
            calls.append(("run", job_id))
            return SimpleNamespace(model_dump=lambda mode: {"artifact_id": "a1", "mode": mode})

    app.state.telegram_ingestion = Ingestion()
    app.state.telegram_media_worker = MediaWorker()
    source, account, job = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    assert (await http.post(f"/api/telegram/sources/{source}/collect")).json() == {"data": {"fetched": 3}}
    assert (await http.post(f"/api/telegram/accounts/{account}/discover", json={"query": "api"})).json() == {"data": {"found": ["@канал"]}}
    assert (await http.post(f"/api/telegram/media/{job}/run")).json() == {"data": {"artifact_id": "a1", "mode": "json"}}
    assert calls == [("collect", source), ("discover", account, "api"), ("run", job)]


async def test_unknown_ids_are_404_for_owner_routes(http):
    unknown = uuid.uuid4()
    assert (await http.get(f"/api/telegram/sources/{unknown}/analytics")).status_code == 404
    assert (await http.post(f"/api/telegram/queue/{unknown}/confirm", json={"expected_revision": 1})).status_code in (404, 422)
    assert (await http.post(f"/api/telegram/queue/{unknown}/cancel", json={"expected_revision": 1})).status_code == 404
    assert (await http.patch(f"/api/telegram/registry/{unknown}", json={"expected_revision": 1, "enabled": True})).status_code == 404


async def test_registry_patch_toggles_enabled_and_rejects_stale_revision_and_bad_types(http):
    bot, target = await route(http)
    stale = await http.patch(f"/api/telegram/registry/{target['id']}", json={"expected_revision": 99, "enabled": True})
    assert stale.status_code == 409
    wrong_type = await http.patch(f"/api/telegram/registry/{target['id']}", json={"expected_revision": target["revision"], "enabled": "yes"})
    assert wrong_type.status_code == 422
    changed = await http.patch(f"/api/telegram/registry/{target['id']}", json={"expected_revision": target["revision"], "enabled": True})
    assert changed.status_code == 200 and changed.json()["data"]["revision"] == target["revision"] + 1


async def test_media_job_for_task_without_assignment_is_refused(http):
    bot, target = await route(http)
    payload = {"bot_id": bot["id"], "target_id": target["id"], "task_id": str(uuid.uuid4()), "kind": "image", "prompt": "p", "provider": "synthetic"}
    assert (await http.post("/api/telegram/media", json=payload)).status_code >= 400
    assert (await http.post("/api/telegram/media", json={**payload, "kind": "bogus"})).status_code == 422


class AgentAuth:
    def __init__(self, task_id, run_id=None):
        self.task_id, self.run_id = task_id, run_id

    async def authenticate(self, request):
        from swarmdeck.api.auth import AuthContext
        from swarmdeck.services.commands import PrincipalKind

        return AuthContext(
            principal_id=self.run_id or uuid.uuid4(), principal_kind=PrincipalKind.run, task_id=self.task_id, run_id=self.run_id, run_epoch=1,
        )


def agent_client(sessionmaker, task_id, run_id=None):
    app = create_app(sessionmaker, OwnerAuth(), agent_authenticator=AgentAuth(task_id, run_id))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")


async def test_agent_routes_refuse_a_task_id_that_is_not_the_runs_own(sessionmaker):
    from test_telegram_integration import SIGNATURE

    own, other = uuid.uuid4(), uuid.uuid4()
    draft = {"bot_id": str(uuid.uuid4()), "target_id": str(uuid.uuid4()), "task_id": str(other), "text": "т", "rubric": "#р", "signature": SIGNATURE}
    media = {"bot_id": draft["bot_id"], "target_id": draft["target_id"], "task_id": str(other), "kind": "image", "prompt": "p", "provider": "synthetic"}
    async with agent_client(sessionmaker, own) as http:
        assert (await http.post("/agent/telegram/drafts", json=draft)).status_code == 403
        assert (await http.post("/agent/telegram/media", json=media)).status_code == 403
        chat = await http.post("/agent/telegram/chat/context", json={"task_id": str(other), "bot_id": draft["bot_id"], "target_id": draft["target_id"]})
        assert chat.status_code in (403, 422)


async def test_agent_routes_for_an_unknown_task_are_not_found(sessionmaker):
    from test_telegram_integration import SIGNATURE

    own = uuid.uuid4()
    draft = {"bot_id": str(uuid.uuid4()), "target_id": str(uuid.uuid4()), "task_id": str(own), "text": "т", "rubric": "#р", "signature": SIGNATURE}
    async with agent_client(sessionmaker, own) as http:
        assert (await http.post("/agent/telegram/drafts", json=draft)).status_code == 404


async def test_model_routes_need_a_gateway_and_valid_input(sessionmaker):
    from test_telegram_integration import SIGNATURE

    task, ids = uuid.uuid4(), {"bot_id": str(uuid.uuid4()), "target_id": str(uuid.uuid4())}
    extra = {"model": "m", "command_id": str(uuid.uuid4())}
    author = {**ids, "task_id": str(task), "text": "т", "rubric": "#р", "signature": SIGNATURE}
    chat = {**ids, "task_id": str(task), "message_id": 1, "text": "привет"}
    cases = [
        ("/agent/telegram/author", author),
        ("/agent/telegram/chat/reply", chat),
        (f"/agent/telegram/drafts/{uuid.uuid4()}/model-review", {"expected_revision": 1}),
    ]
    async with agent_client(sessionmaker, task) as http:
        for path, body in cases:
            assert (await http.post(path, json=body)).status_code == 422  # без model/command_id отказ раньше шлюза
            reply = await http.post(path, json={**body, **extra})
            assert reply.status_code == 503 and reply.json()["error"]["code"] == ErrorCode.dependency_unavailable.value
