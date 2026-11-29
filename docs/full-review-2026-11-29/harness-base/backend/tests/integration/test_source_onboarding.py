"""Подключение провайдера владельцем по HTTP: ключ → источник → модель → включение → техническая проверка (PostgreSQL, источник — MockTransport)."""

import os
import uuid

import httpx
import pytest
from sqlalchemy import select
from test_orchestrator import boot

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import CredentialAuditRow, CredentialCheckRow
from swarmdeck.gateway.db_sources import DbSources
from swarmdeck.gateway.relay import Gateway
from swarmdeck.testing.gateway import Upstream

pytestmark = pytest.mark.pg
OWNER = uuid.UUID(int=81)
SECRET = "synthetic-" + os.urandom(20).hex()


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


def body(**kw):
    return {"schema_version": "0.2", **kw}


@pytest.fixture
async def stack(sessionmaker):
    master, hmac_key = os.urandom(32), os.urandom(32)
    upstream = Upstream(handler=lambda request: httpx.Response(200, json={"data": []}))
    gateway = Gateway(sessionmaker, DbSources(sessionmaker), transport=upstream.transport(), keys=CryptoKeyRing({1: master}, 1))
    app = create_app(
        sessionmaker, FixedOwnerAuthenticator(OWNER), credential_keys=CryptoKeyRing({1: master}, 1), credential_hmac_key=hmac_key, gateway=gateway
    )
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as client:
        yield client, upstream


async def onboard(client, *, enable_credential=True, enable_source=True):
    policy = str(uuid.uuid4())
    created = await client.post("/api/credentials", json=body(
        command_id=str(uuid.uuid4()), expected_revision=None, provider="acme", kind="api_key", zone="owner",
        endpoint_policy_id=policy, secret=SECRET + uuid.uuid4().hex[:6],
    ))
    credential = created.json()["data"]
    if enable_credential:
        enabled = await client.patch(f"/api/credentials/{credential['credential_id']}", json=body(expected_revision=credential["revision"], manual_enabled=True))
        assert enabled.status_code == 200
    source = (await client.post("/api/sources", json=body(
        credential_id=credential["credential_id"], base_url="https://api.acme.example/v1", endpoint_policy_id=policy,
        model_aliases=["fast"], capabilities=["llm.free"],
    ))).json()["data"]
    modelled = await client.put(f"/api/sources/{source['source_id']}/models/fast", json=body(
        expected_revision=source["revision"], upstream_model="acme/fast-1", max_output_cap=4096, default_max_output=512, paid=False, free_confirmed=True,
    ))
    assert modelled.status_code == 200, modelled.text
    source = modelled.json()["data"]
    if enable_source:
        source = (await client.patch(f"/api/sources/{source['source_id']}", json=body(expected_revision=source["revision"], manual_enabled=True))).json()["data"]
    return credential, source


async def test_the_owner_connects_a_provider_and_the_liveness_check_makes_it_routable(stack, sessionmaker, owner_sessionmaker):
    client, upstream = stack
    await boot(sessionmaker)
    credential, source = await onboard(client)
    assert source["technical_health"] == "unverified" and source["manual_enabled"] is True
    assert await DbSources(sessionmaker).candidates("fast") == []  # непроверенный источник маршрутизатор не берёт

    checked = await client.post(f"/api/sources/{source['source_id']}/check")
    assert checked.status_code == 200 and checked.json()["data"] == {"availability": "healthy", "credential_health": "healthy", "source_health": "healthy"}
    request = upstream.requests[-1]
    assert request.method == "GET" and request.url.path == "/v1/models" and request.headers["authorization"].startswith("Bearer synthetic-")
    assert [str(c.source_id) for c in await DbSources(sessionmaker).candidates("fast")] == [source["source_id"]]

    async with transaction(owner_sessionmaker) as session:
        reads = list(await session.scalars(select(CredentialAuditRow).where(CredentialAuditRow.action == "secret_read")))
        checks = list(await session.scalars(select(CredentialCheckRow)))
    assert [(r.purpose, r.context_kind) for r in reads] == [("credential_check", "gateway")]
    assert [(c.method, c.availability, c.purpose) for c in checks] == [("liveness", "healthy", "credential_check")]
    assert SECRET not in checked.text


@pytest.mark.parametrize(
    ("status", "availability", "source_health"),
    [(401, "dead", "dead"), (404, "unsupported", "unverified"), (503, "transient", "transient"), (429, "transient", "transient")],
)
async def test_the_check_reports_what_was_seen_and_never_invents_a_healthy_source(stack, sessionmaker, status, availability, source_health):
    client, upstream = stack
    await boot(sessionmaker)
    upstream.handler = lambda request: httpx.Response(status, json={"error": "x"})
    _, source = await onboard(client)
    result = (await client.post(f"/api/sources/{source['source_id']}/check")).json()["data"]
    assert result["availability"] == availability and result["source_health"] == source_health
    assert await DbSources(sessionmaker).candidates("fast") == []


async def test_a_dead_key_can_be_rechecked_and_comes_back_when_the_provider_accepts_it(stack, sessionmaker):
    client, upstream = stack
    await boot(sessionmaker)
    upstream.handler = lambda request: httpx.Response(401)
    _, source = await onboard(client)
    assert (await client.post(f"/api/sources/{source['source_id']}/check")).json()["data"]["credential_health"] == "dead"
    upstream.handler = lambda request: httpx.Response(200, json={"data": []})
    assert (await client.post(f"/api/sources/{source['source_id']}/check")).json()["data"]["credential_health"] == "healthy"


async def test_the_check_needs_enabled_key_and_source_and_a_ready_network(stack, sessionmaker):
    client, upstream = stack
    _, source = await onboard(client, enable_credential=False, enable_source=False)
    not_ready = await client.post(f"/api/sources/{source['source_id']}/check")
    assert not_ready.status_code in (409, 423, 503) and upstream.sent == 0  # сеть не готова: наружу ничего не уходит

    await boot(sessionmaker)
    disabled = await client.post(f"/api/sources/{source['source_id']}/check")
    assert disabled.status_code == 403 and upstream.sent == 0  # включить должен владелец
    assert (await client.post(f"/api/sources/{uuid.uuid4()}/check")).status_code == 404


async def test_a_source_under_another_endpoint_policy_than_its_key_is_refused(stack):
    client, _ = stack
    credential = (await client.post("/api/credentials", json=body(
        command_id=str(uuid.uuid4()), expected_revision=None, provider="acme", kind="api_key", zone="owner",
        endpoint_policy_id=str(uuid.uuid4()), secret=SECRET + uuid.uuid4().hex[:6],
    ))).json()["data"]
    refused = await client.post("/api/sources", json=body(
        credential_id=credential["credential_id"], base_url="https://api.acme.example/v1", endpoint_policy_id=str(uuid.uuid4()),
        model_aliases=["fast"], capabilities=["llm.free"],
    ))
    assert refused.status_code == 422 and refused.json()["error"]["code"] == "validation_error"
    assert (await client.get("/api/sources")).json()["data"]["items"] == []
