"""API переключателей возможностей и перезапуска службы: ревизия, проверка списка, подтверждение, один вызов хука."""

import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=0xFEA7)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


def command(payload, revision=None, command_id=None):
    return {"schema_version": "0.2", "command_id": str(command_id or uuid.uuid4()), "expected_revision": revision, "payload": payload}


@pytest.fixture
async def stack(sessionmaker):
    restarts = []
    app = create_app(
        sessionmaker, FixedOwnerAuthenticator(OWNER),
        features_configured={"search": True, "browser": True, "sandbox": False},
        features_running={"search": True, "browser": True, "sandbox": False},
        request_restart=lambda: restarts.append(1),
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        yield client, restarts


async def test_the_list_shows_configured_running_and_whether_a_restart_is_needed(stack):
    client, _ = stack
    view = (await client.get("/api/settings/features")).json()
    assert view["revision"] == "1" and {i["feature"]: (i["configured"], i["running"], i["restart_needed"]) for i in view["features"]} == {
        "search": (True, True, False), "browser": (True, True, False), "sandbox": (False, False, False)}


async def test_switching_a_feature_off_needs_the_current_revision_and_marks_a_restart(stack):
    client, _ = stack
    changed = await client.patch("/api/settings/features", json=command({"disabled": ["browser"]}, "1"))
    assert changed.status_code == 200
    items = {i["feature"]: i for i in changed.json()["result"]["features"]}
    assert items["browser"]["disabled_by_owner"] is True and items["browser"]["restart_needed"] is True and items["search"]["restart_needed"] is False
    stale = await client.patch("/api/settings/features", json=command({"disabled": []}, "1"))
    assert stale.status_code == 409 and stale.json()["error"]["code"] == "stale_revision"
    for bad in (["bot"], ["search", "search"], "search"):
        refused = await client.patch("/api/settings/features", json=command({"disabled": bad}, "2"))
        assert refused.status_code == 422, bad
    no_revision = await client.patch("/api/settings/features", json=command({"disabled": []}, None))
    assert no_revision.status_code == 422
    assert (await client.get("/api/settings/features")).json()["revision"] == "2"  # отказы ничего не изменили


async def test_a_restart_needs_an_explicit_confirmation_and_runs_the_hook_once_per_command(stack):
    client, restarts = stack
    refused = await client.post("/api/system/restart", json=command({"confirm": False}))
    assert refused.status_code == 422 and restarts == []
    same = uuid.uuid4()
    first = await client.post("/api/system/restart", json=command({"confirm": True}, command_id=same))
    again = await client.post("/api/system/restart", json=command({"confirm": True}, command_id=same))  # повтор той же команды
    assert first.status_code == 200 and first.json()["result"] == {"restarting": True} and again.status_code == 200
    assert restarts == [1]  # второй вызов — воспроизведение ответа, выхода второй раз нет


async def test_without_a_restart_hook_the_endpoint_is_unavailable(sessionmaker):
    app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        unavailable = await client.post("/api/system/restart", json=command({"confirm": True}))
    assert unavailable.status_code == 503
