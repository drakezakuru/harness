"""Канал служб: личность — сокет; вне /internal/ пути нет; новые маршруты хоста (состояние, профиль, запуск)."""

import uuid

import httpx
import pytest

from swarmdeck.api.service_channel import bind_unix_socket, build_service_app
from swarmdeck.core.db import transaction
from swarmdeck.services import readiness
from swarmdeck.testing.factories import digest
from swarmdeck.testing.hosts import ALLOW, CAPS, DENY, EXECUTOR

pytestmark = pytest.mark.pg


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


def command(payload, *, revision=None):
    return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": revision, "payload": payload}


@pytest.fixture
async def host(sessionmaker):
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=build_service_app(sessionmaker, "hostctl")), base_url="http://t")
    yield client
    await client.aclose()


async def test_paths_outside_internal_do_not_exist_on_the_service_channel(host):
    for path in ("/api/system", "/agent/run", "/v1/models", "/sse/events", "/"):
        assert (await host.get(path)).status_code == 404


async def test_unknown_service_kinds_get_no_channel(sessionmaker):
    with pytest.raises(ValueError):
        build_service_app(sessionmaker, "gateway")


async def test_state_profile_and_dispatch_flow_for_the_host_verifier(host, sessionmaker):
    state = (await host.get("/internal/host/state")).json()
    assert state["profile_configured"] is False and state["dispatch_ready"] is False

    done = await host.post("/internal/resources/profile", json=command({"caps": CAPS, "executor": EXECUTOR}, revision=state["resource_profile_revision"]))
    assert done.status_code == 200, done.text
    state = (await host.get("/internal/host/state")).json()
    assert state["profile_configured"] is True

    # без действующей готовности сети запуск открыть нельзя
    refused = await host.post("/internal/host/dispatch", json=command({"ready": True}, revision=state["system_revision"]))
    assert refused.status_code == 503 and refused.json()["error"]["code"] == "network_not_ready"

    async with transaction(sessionmaker) as session:
        ctx = await readiness.get_host_context(session)
        await readiness.declare_host_context(
            session, expected_revision=ctx.revision, environment="test", boot_id=uuid.UUID(int=0xB007), network_generation=1,
            policy_digest=digest("policy"), docker_backend="nftables", required_flows=[ALLOW, DENY], readiness_ttl_ms=60000,
        )
    state = (await host.get("/internal/host/state")).json()
    report = {
        "environment": "test", "boot_id": str(uuid.UUID(int=0xB007)), "restore_epoch": state["restore_epoch"], "network_generation": "1",
        "policy_digest": digest("policy"), "docker_backend": "nftables", "resource_profile_revision": state["resource_profile_revision"],
        "ipv4": "verified", "ipv6": "disabled_verified",
        "flow_results": [
            {"flow_id": ALLOW.flow_id, "result": "allow_verified", "evidence_id": str(uuid.uuid4())},
            {"flow_id": DENY.flow_id, "result": "deny_verified", "evidence_id": str(uuid.uuid4())},
        ],
    }
    assert (await host.post("/internal/host/readiness", json=command(report))).status_code == 200
    opened = await host.post("/internal/host/dispatch", json=command({"ready": True}, revision=state["system_revision"]))
    assert opened.status_code == 200 and opened.json()["result"]["dispatch_ready"] is True

    state = (await host.get("/internal/host/state")).json()
    closed = await host.post("/internal/host/dispatch", json=command({"ready": False}, revision=state["system_revision"]))
    assert closed.status_code == 200 and closed.json()["result"]["dispatch_ready"] is False


def test_the_socket_is_private_and_a_regular_file_is_never_replaced(tmp_path):
    path = tmp_path / "run" / "hostctl.sock"
    sock = bind_unix_socket(path)
    try:
        assert path.stat().st_mode & 0o777 == 0o600
    finally:
        sock.close()
    again = bind_unix_socket(path)  # прежний файл сокета заменяется
    again.close()
    plain = tmp_path / "run" / "plain.sock"
    plain.write_text("x")
    with pytest.raises(FileExistsError):
        bind_unix_socket(plain)
