"""HTTP: СТОП ВСЁ — команды владельца, снимок системы и подтверждения участников (служебная поверхность)."""

import asyncio
import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.testing import (
    FixedContextAuthenticator,
    FixedOwnerAuthenticator,
    FixedServiceAuthenticator,
)
from swarmdeck.core.db import transaction
from swarmdeck.services import stop
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode
from swarmdeck.wire.types import parse_time

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=41)
PARTICIPANTS = ["agent_runtime", "gateway", "sandbox_actuator"]


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


def command(payload, *, revision=None):
    return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": revision, "payload": payload}


def error_of(response, status, code: ErrorCode) -> dict:
    assert response.status_code == status, response.text
    body = response.json()
    assert set(body) == {"schema_version", "error"} and body["error"]["code"] == code.value
    return body["error"]


@pytest.fixture
async def world(sessionmaker):
    """Владелец + по клиенту на каждого участника СТОП (служебная личность задаётся каналом)."""
    async with transaction(sessionmaker) as session:
        for name in PARTICIPANTS:
            await stop.configure_participant(session, name, configured=True)
    clients = {}

    def make(name, **apps):
        app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER), **apps)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        clients[name] = client
        return client

    owner = make("owner")
    services = {n: make(n, service_authenticator=FixedServiceAuthenticator(n)) for n in PARTICIPANTS}
    yield owner, services, make
    for client in clients.values():
        await client.aclose()


async def system_view(owner):
    return (await owner.get("/api/system")).json()["data"]


async def send_ack(client, barrier, *, state="stopped", epoch=None, refs=()):
    return await client.post(
        "/internal/system/stop-ack",
        json=command({"barrier_id": barrier["barrier_id"], "stop_epoch": epoch or barrier["stop_epoch"],
                      "state": state, "pending_refs": list(refs)}),
    )


async def test_stop_is_accepted_then_confirmed_by_participants_then_resumed(world, sessionmaker):
    owner, services, _ = world
    run = await start_run(sessionmaker)
    before = await system_view(owner)
    assert before["paused"] is False and before["stop_barrier"] is None and before["holds"] == []

    body = command({})
    accepted = await owner.post("/api/system/stop", json=body)
    assert accepted.status_code == 202, accepted.text
    data = accepted.json()
    assert data["status"] == "accepted" and data["entity_ref"]["type"] == "stop_barrier"
    barrier = data["result"]
    assert barrier["state"] == "requested" and barrier["stop_epoch"] == "1"
    assert barrier["required_participants"] == PARTICIPANTS

    replay = await owner.post("/api/system/stop", json=body)
    assert replay.status_code == 202 and replay.json()["replayed"] is True
    assert replay.json()["result"]["barrier_id"] == barrier["barrier_id"]

    view = await system_view(owner)
    assert view["paused"] is True and view["stop_barrier"]["state"] == "requested"
    assert view["holds"][0]["kind"] == "system" and view["stop_epoch"] == "1"
    uuid.UUID(view["system_id"])

    for name in PARTICIPANTS[:-1]:
        r = await send_ack(services[name], barrier)
        assert r.status_code == 200 and r.json()["result"]["state"] == "in_progress"
    last = await send_ack(services[PARTICIPANTS[-1]], barrier)
    done = last.json()["result"]
    assert done["state"] == "stopped" and len(done["acks"]) == 3
    assert parse_time(done["completed_at"]) - parse_time(done["requested_at"]) < __import__("datetime").timedelta(seconds=5)

    # агент с прежним токеном остановлен, новая работа отвергается
    hb = await owner.post("/agent/heartbeat", json={"schema_version": "0.2"}, headers={"Authorization": f"Bearer {run.run_token}"})
    error_of(hb, 409, ErrorCode.stale_run)
    created = await owner.post("/api/tasks", json=command({"goal": "новая", "role": "auto", "important": False,
                                                          "input_artifact_ids": [], "template_id": None, "template_revision": None}))
    error_of(created, 423, ErrorCode.system_paused)

    view = await system_view(owner)
    assert view["stop_barrier"]["state"] == "stopped"
    resumed = await owner.post("/api/system/resume", json=command({"barrier_id": barrier["barrier_id"]}, revision=view["revision"]))
    assert resumed.status_code == 200 and resumed.json()["result"]["paused"] is False
    again = await owner.post("/api/tasks", json=command({"goal": "после СТОП", "role": "auto", "important": False,
                                                        "input_artifact_ids": [], "template_id": None, "template_revision": None}))
    assert again.status_code == 201  # допуск вернулся, но токены прежнего run не ожили (см. выше)


async def test_resume_without_fresh_readiness_is_refused(world):
    owner, services, _ = world  # dispatch_ready не выдан: окружение «новое»
    barrier = (await owner.post("/api/system/stop", json=command({}))).json()["result"]
    for name in PARTICIPANTS:
        await send_ack(services[name], barrier)
    view = await system_view(owner)
    resumed = await owner.post("/api/system/resume", json=command({"barrier_id": barrier["barrier_id"]}, revision=view["revision"]))
    error_of(resumed, 503, ErrorCode.network_not_ready)
    assert (await system_view(owner))["paused"] is True


async def test_resume_works_once_readiness_is_fresh_and_only_with_the_current_revision(world, sessionmaker):
    owner, services, _ = world
    await start_run(sessionmaker)  # даёт dispatch_ready=true
    barrier = (await owner.post("/api/system/stop", json=command({}))).json()["result"]
    for name in PARTICIPANTS:
        await send_ack(services[name], barrier)
    view = await system_view(owner)

    stale = await owner.post("/api/system/resume", json=command({"barrier_id": barrier["barrier_id"]}, revision="999"))
    assert error_of(stale, 409, ErrorCode.stale_revision)["current_revision"] == view["revision"]
    no_rev = await owner.post("/api/system/resume", json=command({"barrier_id": barrier["barrier_id"]}))
    error_of(no_rev, 422, ErrorCode.validation_error)

    ok = await owner.post("/api/system/resume", json=command({"barrier_id": barrier["barrier_id"]}, revision=view["revision"]))
    assert ok.status_code == 200, ok.text
    snapshot = ok.json()["result"]
    assert snapshot["paused"] is False and snapshot["stop_barrier"] is None and snapshot["stop_epoch"] == "1"
    again = await owner.post("/api/system/resume", json=command({"barrier_id": barrier["barrier_id"]}, revision=snapshot["revision"]))
    error_of(again, 409, ErrorCode.state_conflict)


async def test_degraded_stop_cannot_be_resumed_and_shows_who_is_pending(world, sessionmaker):
    owner, services, _ = world
    await start_run(sessionmaker)
    barrier = (await owner.post("/api/system/stop", json=command({}))).json()["result"]
    ref = str(uuid.uuid4())
    await send_ack(services["gateway"], barrier, state="degraded", refs=[ref])
    await send_ack(services["sandbox_actuator"], barrier)
    final = (await send_ack(services["agent_runtime"], barrier)).json()["result"]
    assert final["state"] == "degraded"
    assert next(a for a in final["acks"] if a["participant"] == "gateway")["pending_refs"] == [ref]
    view = await system_view(owner)
    resumed = await owner.post("/api/system/resume", json=command({"barrier_id": barrier["barrier_id"]}, revision=view["revision"]))
    error_of(resumed, 409, ErrorCode.state_conflict)
    assert (await system_view(owner))["paused"] is True


async def test_concurrent_stop_commands_create_a_single_barrier(world):
    owner, _, _ = world
    responses = await asyncio.gather(*[owner.post("/api/system/stop", json=command({})) for _ in range(4)])
    assert {r.status_code for r in responses} == {202}
    assert len({r.json()["result"]["barrier_id"] for r in responses}) == 1
    assert (await system_view(owner))["stop_epoch"] == "1"


async def test_acks_come_only_from_an_authenticated_service_for_the_current_epoch(world, sessionmaker):
    owner, services, make = world
    barrier = (await owner.post("/api/system/stop", json=command({}))).json()["result"]
    # без служебной аутентификации (по умолчанию закрыта) и владельцем подтвердить нельзя
    error_of(await send_ack(owner, barrier), 401, ErrorCode.unauthenticated)
    # устаревшая эпоха
    error_of(await send_ack(services["gateway"], barrier, epoch="9"), 409, ErrorCode.state_conflict)
    # незарегистрированная служба
    ghost = make("ghost", service_authenticator=FixedServiceAuthenticator("not_a_participant"))
    error_of(await send_ack(ghost, barrier), 403, ErrorCode.forbidden)
    # неизвестный барьер
    bogus = dict(barrier, barrier_id=str(uuid.uuid4()))
    error_of(await send_ack(services["gateway"], bogus), 404, ErrorCode.not_found)
    # revision у служебной команды не допускается; лишние поля — тоже
    wrong = await services["gateway"].post("/internal/system/stop-ack", json=command({"barrier_id": barrier["barrier_id"], "stop_epoch": "1", "state": "stopped", "pending_refs": []}, revision="1"))
    error_of(wrong, 422, ErrorCode.validation_error)
    extra = await services["gateway"].post("/internal/system/stop-ack", json=command({"barrier_id": barrier["barrier_id"], "stop_epoch": "1", "state": "stopped", "pending_refs": [], "participant": "agent_runtime"}))
    error_of(extra, 422, ErrorCode.validation_error)  # личность из тела не принимается
    assert (await system_view(owner))["stop_barrier"]["state"] == "requested"


async def test_agents_and_garbage_cannot_stop_the_system(world, sessionmaker):
    owner, _, make = world
    run = AuthContext(principal_id=uuid.uuid4(), principal_kind=PrincipalKind.run, run_id=uuid.uuid4(), task_id=uuid.uuid4())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(sessionmaker, FixedContextAuthenticator(run))), base_url="http://t") as agent:
        error_of(await agent.post("/api/system/stop", json=command({})), 403, ErrorCode.forbidden)
        error_of(await agent.get("/api/system"), 403, ErrorCode.forbidden)
    error_of(await owner.post("/api/system/stop", json=command({"surprise": 1})), 422, ErrorCode.validation_error)
    assert (await system_view(owner))["paused"] is False


async def test_stop_ignores_a_stale_revision_hint_because_it_must_never_be_blocked(world):
    owner, _, _ = world
    stop_now = await owner.post("/api/system/stop", json=command({}, revision="12345"))
    assert stop_now.status_code == 202 and stop_now.json()["result"]["stop_epoch"] == "1"
