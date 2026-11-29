"""HTTP: служебная поверхность хоста (C14/C12) и обзор ресурсов владельца. Личность службы задаёт канал."""

import uuid

import httpx
import pytest

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator, FixedServiceAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.services import resources
from swarmdeck.testing.factories import digest
from swarmdeck.testing.hosts import ALLOW, CAPS, DENY, EXECUTOR, FREE, GIB
from swarmdeck.wire.errors import ErrorCode

pytestmark = pytest.mark.pg

OWNER = uuid.UUID(int=77)
SERVICES = ("hostctl", "sandbox_actuator", "gateway")


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


def command(payload, *, revision=None, command_id=None):
    return {"schema_version": "0.2", "command_id": command_id or str(uuid.uuid4()), "expected_revision": revision, "payload": payload}


def error_of(response, status, code: ErrorCode) -> dict:
    assert response.status_code == status, response.text
    body = response.json()
    assert body["error"]["code"] == code.value
    return body["error"]


@pytest.fixture
async def world(sessionmaker):
    clients = []

    def make(**apps):
        app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER), **apps)
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t")
        clients.append(client)
        return client

    owner = make()
    services = {name: make(service_authenticator=FixedServiceAuthenticator(name)) for name in SERVICES}
    # служба, пришедшая на поверхность владельца: личность — служебная, не владельца
    services["as_owner_surface"] = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(sessionmaker, FixedServiceAuthenticator("hostctl"))),
        base_url="http://t",
    )
    clients.append(services["as_owner_surface"])
    yield owner, services
    for client in clients:
        await client.aclose()


def context_payload(**kw):
    values = {
        "environment": "test", "boot_id": str(uuid.UUID(int=0xB007)), "network_generation": 1,
        "policy_digest": digest("policy"), "docker_backend": "nftables",
        "required_flows": [ALLOW.model_dump(mode="json"), DENY.model_dump(mode="json")], "readiness_ttl_ms": 60000,
    }
    values.update(kw)
    return values


def report_payload(profile_revision="1", **kw):
    values = {
        "environment": "test", "boot_id": str(uuid.UUID(int=0xB007)), "restore_epoch": "0", "network_generation": "1",
        "policy_digest": digest("policy"), "docker_backend": "nftables", "resource_profile_revision": profile_revision,
        "ipv4": "verified", "ipv6": "disabled_verified",
        "flow_results": [
            {"flow_id": ALLOW.flow_id, "result": "allow_verified", "evidence_id": str(uuid.uuid4())},
            {"flow_id": DENY.flow_id, "result": "deny_verified", "evidence_id": str(uuid.uuid4())},
        ],
    }
    values.update(kw)
    return values


async def configure_pool(sessionmaker):
    async with transaction(sessionmaker) as session:
        return await resources.configure_profile(session, expected_revision="1", caps=CAPS, executor=EXECUTOR)


async def test_only_the_host_verifier_may_declare_the_context_and_the_identity_comes_from_the_channel(world):
    owner, services = world
    body = command(context_payload(), revision="1")
    error_of(await services["gateway"].post("/internal/host/context", json=body), 403, ErrorCode.forbidden)
    error_of(await services["sandbox_actuator"].post("/internal/host/context", json=body), 403, ErrorCode.forbidden)
    error_of(await owner.post("/internal/host/context", json=body), 401, ErrorCode.unauthenticated)  # владелец — не служба

    done = await services["hostctl"].post("/internal/host/context", json=body)
    assert done.status_code == 200, done.text
    result = done.json()["result"]
    assert result["revision"] == "2" and result["network_generation"] == "1" and len(result["required_flows"]) == 2


async def test_context_payloads_are_strict(world):
    _, services = world
    host = services["hostctl"]
    for bad in (
        command({}, revision="1"),  # пустое тело
        command({"network_generation": None}, revision="1"),  # явный null — не «сбросить»
        command({"environment": "Bad Env"}, revision="1"),
        command({"destination": "http://evil"}, revision="1"),  # лишнее поле
        command({"required_flows": [{"flow_id": "x", "destination_ref": "http://evil/"}]}, revision="1"),
        command({"policy_digest": "sha256:short"}, revision="1"),
    ):
        error_of(await host.post("/internal/host/context", json=bad), 422, ErrorCode.validation_error)
    error_of(await host.post("/internal/host/context", json=command(context_payload())), 422, ErrorCode.validation_error)  # без ревизии
    error_of(await host.post("/internal/host/context", json=command(context_payload(), revision="9")), 409, ErrorCode.stale_revision)


async def test_readiness_reported_over_http_becomes_the_proof_the_snapshot_shows(world, sessionmaker):
    owner, services = world
    host = services["hostctl"]
    await configure_pool(sessionmaker)
    assert (await host.post("/internal/host/context", json=command(context_payload(), revision="1"))).status_code == 200

    # состояние присылать нельзя; чужая служба — нельзя
    error_of(await host.post("/internal/host/readiness", json=command(report_payload("2", state="ready"))), 422, ErrorCode.validation_error)
    error_of(await services["gateway"].post("/internal/host/readiness", json=command(report_payload("2"))), 403, ErrorCode.forbidden)
    error_of(await host.post("/internal/host/readiness", json=command(report_payload("2"), revision="1")), 422, ErrorCode.validation_error)

    bad = await host.post("/internal/host/readiness", json=command(report_payload("2", ipv4="failed")))
    assert bad.status_code == 200 and bad.json()["result"]["state"] == "not_ready"
    assert (await owner.get("/api/system")).json()["data"]["readiness_id"] is None

    good = await host.post("/internal/host/readiness", json=command(report_payload("2")))
    record = good.json()["result"]
    assert record["state"] == "ready" and record["environment"] == "test"
    assert (await owner.get("/api/system")).json()["data"]["readiness_id"] == record["readiness_id"]


async def test_a_replayed_command_returns_the_same_record_instead_of_recording_twice(world, sessionmaker, owner_sessionmaker):
    _, services = world
    await configure_pool(sessionmaker)
    await services["hostctl"].post("/internal/host/context", json=command(context_payload(), revision="1"))
    body = command(report_payload("2"))
    first = await services["hostctl"].post("/internal/host/readiness", json=body)
    second = await services["hostctl"].post("/internal/host/readiness", json=body)
    assert (first.json()["replayed"], second.json()["replayed"]) == (False, True)
    assert {**first.json(), "replayed": None} == {**second.json(), "replayed": None}  # тот же результат, запись одна
    async with transaction(owner_sessionmaker) as session:
        from sqlalchemy import text

        assert (await session.execute(text("SELECT count(*) FROM network_readiness"))).scalar_one() == 1


async def test_metrics_come_from_the_host_side_only_and_unknown_stays_unknown(world, sessionmaker, owner_sessionmaker):
    _, services = world
    ok = {**FREE, "cpu_free_millicores": None}
    for name in ("hostctl", "sandbox_actuator"):
        assert (await services[name].post("/internal/resources/metrics", json=command(ok))).status_code == 200
    error_of(await services["gateway"].post("/internal/resources/metrics", json=command(ok)), 403, ErrorCode.forbidden)
    for bad in ({"ram_free_bytes": -1}, {"ram_free_bytes": "много"}, {"swap_free": 1}):
        error_of(await services["hostctl"].post("/internal/resources/metrics", json=command(bad)), 422, ErrorCode.validation_error)
    async with transaction(owner_sessionmaker) as session:
        from sqlalchemy import text

        row = (await session.execute(text("SELECT ram_free_bytes, cpu_free_millicores, measured_at IS NOT NULL FROM resource_metrics"))).one()
    assert tuple(row) == (FREE["ram_free_bytes"], None, True)  # NULL сохранён как «не измерено», а не как 0


async def lease_in(sessionmaker):
    await configure_pool(sessionmaker)
    async with transaction(sessionmaker) as session:
        await resources.record_metrics(session, **FREE)
    async with transaction(sessionmaker) as session:
        lease = await resources.reserve(session, kind="browser_process", request={"ram_bytes": GIB, "cpu_millicores": 0, "pids": 0, "disk_bytes": 0, "inodes": 0})
        await session.flush()
    return lease


async def test_the_actuator_activates_renews_and_confirms_the_release_of_a_lease(world, sessionmaker):
    owner, services = world
    actuator = services["sandbox_actuator"]
    lease = await lease_in(sessionmaker)
    base = f"/internal/resources/leases/{lease.resource_lease_id}"

    error_of(await services["hostctl"].post(f"{base}/activate", json=command({"physical_ref": "c-1"}, revision="1")), 403, ErrorCode.forbidden)
    error_of(await actuator.post(f"{base}/activate", json=command({"physical_ref": "c-1"})), 422, ErrorCode.validation_error)  # без ревизии
    error_of(await actuator.post(f"{base}/activate", json=command({"physical_ref": "c-1"}, revision="7")), 409, ErrorCode.stale_revision)
    error_of(await actuator.post("/internal/resources/leases/not-a-uuid/activate", json=command({"physical_ref": "c-1"}, revision="1")), 404, ErrorCode.not_found)
    error_of(await actuator.post(f"/internal/resources/leases/{uuid.uuid4()}/activate", json=command({"physical_ref": "c-1"}, revision="1")), 404, ErrorCode.not_found)

    body = command({"physical_ref": "container-7"}, revision="1")
    activated = await actuator.post(f"{base}/activate", json=body)
    assert activated.status_code == 200 and activated.json()["result"]["state"] == "active"
    assert activated.json()["result"]["physical_ref"] == "container-7"  # на служебной поверхности ссылка есть
    replay = (await actuator.post(f"{base}/activate", json=body)).json()
    assert replay["replayed"] is True and {**replay, "replayed": None} == {**activated.json(), "replayed": None}

    renewed = await actuator.post(f"{base}/renew", json=command({}, revision="2"))
    assert renewed.json()["result"]["revision"] == "3"

    release = command({"ack_id": str(uuid.uuid4()), "absence_confirmed": True})
    error_of(await actuator.post(f"{base}/release", json=release), 409, ErrorCode.state_conflict)  # ещё не releasing
    error_of(await actuator.post(f"{base}/release", json=command({"ack_id": str(uuid.uuid4()), "absence_confirmed": False})), 422, ErrorCode.validation_error)
    error_of(await actuator.post(f"{base}/release", json=command({"ack_id": str(uuid.uuid4()), "absence_confirmed": "yes"})), 422, ErrorCode.validation_error)

    async with transaction(sessionmaker) as session:
        await resources.begin_release(session, lease.resource_lease_id)
    replayed_refusal = await actuator.post(f"{base}/release", json=release)  # та же команда: сохранённый отказ, не повтор эффекта
    assert replayed_refusal.status_code == 409 and replayed_refusal.json()["error"]["code"] == "state_conflict"
    fresh = command({"ack_id": str(uuid.uuid4()), "absence_confirmed": True})  # новая команда после начала освобождения
    done = await actuator.post(f"{base}/release", json=fresh)
    assert done.status_code == 200 and done.json()["result"]["state"] == "released"


async def test_the_owner_sees_amounts_and_states_but_never_physical_references(world, sessionmaker):
    owner, services = world
    lease = await lease_in(sessionmaker)
    await services["sandbox_actuator"].post(
        f"/internal/resources/leases/{lease.resource_lease_id}/activate", json=command({"physical_ref": "secret-container-id"}, revision="1")
    )

    view = (await owner.get("/api/resources")).json()
    assert view["usage"]["configured"] is True and view["usage"]["committed"]["ram_bytes"] == GIB
    assert view["usage"]["available"]["ram_bytes"] == CAPS["ram_bytes"] - GIB
    (item,) = view["leases"]
    assert item["state"] == "active" and item["ram_bytes"] == GIB and item["physical_ref"] is None
    assert "secret-container-id" not in (await owner.get("/api/resources")).text
    error_of(await services["as_owner_surface"].get("/api/resources"), 403, ErrorCode.forbidden)  # служба — не владелец


async def test_the_owner_sees_the_host_readiness_in_words_and_no_service_can_read_it_as_owner(world, sessionmaker):
    owner, services = world
    empty = (await owner.get("/api/host")).json()["data"]
    assert empty["ready"] is False and empty["verified_at"] is None and "no_record" in empty["reasons"]

    host = services["hostctl"]
    assert (await host.post("/internal/host/context", json=command(context_payload(), revision="1"))).status_code == 200
    declared = (await owner.get("/api/host")).json()["data"]
    assert {f["flow_id"] for f in declared["flows"]} == {ALLOW.flow_id, DENY.flow_id} and all(f["verdict"] == "не проверялся" for f in declared["flows"])

    await configure_pool(sessionmaker)
    state = (await host.get("/internal/host/state")).json()
    done = await host.post("/internal/host/readiness", json=command(report_payload(profile_revision=state["resource_profile_revision"])))
    assert done.status_code == 200, done.text
    ready = (await owner.get("/api/host")).json()["data"]
    assert ready["ready"] is True and ready["ipv6"] == "disabled_verified" and ready["docker_backend"] == "nftables"
    assert {f["verdict"] for f in ready["flows"]} == {"разрешён и подтверждён", "закрыт и подтверждён"}
    error_of(await services["as_owner_surface"].get("/api/host"), 403, ErrorCode.forbidden)
