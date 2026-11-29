"""L10-SMALL-MODEL: регистрация exact-мостов в домене ключей и маршрутизация шлюза (PostgreSQL).

Ключи синтетические, upstream — MockTransport; проверяются реальные сервисы C18, шифрование
мастер-ключом, выбор маршрута по алиасу и явный отказ без тихой подмены мёртвых провайдеров.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import replace

import httpx
import pytest
from sqlalchemy import func, select, text

from swarmdeck.agents.service_port import gateway_chat
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import CredentialRow, SourceRow
from swarmdeck.core.models.source_models import SourceModelRow
from swarmdeck.gateway.db_sources import DbSources
from swarmdeck.gateway.relay import Gateway, JsonResult
from swarmdeck.services import agent_model_settings
from swarmdeck.services import small_model_sources as sms
from swarmdeck.testing.gateway import Upstream, auth_of, chat_body, completion
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

ACTOR = "owner-test"
SECRET = "synthetic-bridge-client-token-not-a-real-secret"


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture(autouse=True)
def _bridge_allowlist(monkeypatch):
    monkeypatch.setenv(
        "SWARMDECK_BRIDGE_URLS",
        f"{sms.PRIMARY_ROUTE.base_url},{sms.RESERVE_ROUTE.base_url}",
    )


@pytest.fixture
def material():
    master, hmac_key = os.urandom(32), os.urandom(32)
    while master == hmac_key:
        hmac_key = os.urandom(32)
    return CryptoKeyRing({1: master}, 1), hmac_key


@pytest.fixture
async def run(sessionmaker):
    return await start_run(sessionmaker, capabilities=("llm.free",))


async def register(sessionmaker, material, route=None, *, secret=SECRET, healthy=True, **kw):
    route = route or sms.PRIMARY_ROUTE
    keys, hmac_key = material
    async with transaction(sessionmaker) as session:
        registration = await sms.register_route(
            session, route, secret=secret, master_keys=keys, hmac_key=hmac_key, actor_id=ACTOR, **kw,
        )
        if healthy:
            registration = await sms.mark_route_health(session, registration, "healthy", actor_id=ACTOR)
    return registration


async def test_register_encrypts_secret_and_creates_bridge_source(sessionmaker, material):
    registration = await register(sessionmaker, material)
    assert registration.created is True
    assert registration.credential.manual_enabled is True
    assert registration.credential.technical_health == "healthy"
    assert registration.source.manual_enabled is True
    assert registration.source.technical_health == "healthy"
    async with transaction(sessionmaker) as session:
        credential = await session.get(CredentialRow, uuid.UUID(registration.credential.credential_id))
        source = await session.get(SourceRow, uuid.UUID(registration.source.source_id))
        model = await session.get(SourceModelRow, (source.source_id, sms.PRIMARY_ROUTE.alias))
        assert credential.secret_ciphertext is not None
        assert SECRET.encode() not in credential.secret_ciphertext
        assert credential.secret_hmac is not None
        assert credential.zone == "owner"
        assert credential.kind == "bridge"
        assert source.kind == "bridge"
        assert source.protocol == "openai_chat"
        assert source.base_url == "http://127.0.0.1:12081/v1"
        assert "llm.free" in source.capabilities
        assert model.upstream_model == "mango13/deepseek-v4.1-flash-1017"
        assert model.paid is False and model.free_confirmed is True


async def test_register_is_idempotent(sessionmaker, material):
    first = await register(sessionmaker, material)
    second = await register(sessionmaker, material)
    assert second.created is False
    assert second.credential.credential_id == first.credential.credential_id
    assert second.source.source_id == first.source.source_id
    async with transaction(sessionmaker) as session:
        count = await session.scalar(
            select(func.count()).select_from(SourceRow).where(SourceRow.base_url == sms.PRIMARY_ROUTE.base_url)
        )
        assert count == 1


async def test_dead_provider_route_not_registered(sessionmaker, material):
    keys, hmac_key = material
    route = replace(sms.PRIMARY_ROUTE, alias="own/dead", upstream_model="mango11/claude-opus-5-5")
    with pytest.raises(SwarmError) as caught:
        async with transaction(sessionmaker) as session:
            await sms.register_route(
                session, route, secret=SECRET, master_keys=keys, hmac_key=hmac_key, actor_id=ACTOR,
            )
    assert caught.value.code is ErrorCode.validation_error
    async with transaction(sessionmaker) as session:
        assert await session.scalar(select(func.count()).select_from(SourceRow)) == 0
        assert await session.scalar(select(func.count()).select_from(CredentialRow)) == 0


async def test_gateway_routes_alias_to_exact_bridge(sessionmaker, material, run):
    await register(sessionmaker, material)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=completion(120, 30, model="deepseek-v4.1-flash"))

    gateway = Gateway(
        sessionmaker, DbSources(sessionmaker), transport=Upstream(handler).transport(), keys=material[0],
    )
    try:
        result = await gateway.chat(
            auth=auth_of(run, "llm.free"), run_token=run.run_token,
            raw_body=chat_body(sms.PRIMARY_ROUTE.alias, max_tokens=256),
            idempotency_key=uuid.uuid4(), correlation_id="corr-l10",
        )
        assert isinstance(result, JsonResult)
        assert result.status == 200
        assert seen["url"] == "http://127.0.0.1:12081/v1/chat/completions"
        assert seen["auth"] == f"Bearer {SECRET}"
        assert seen["body"]["model"] == "mango13/deepseek-v4.1-flash-1017"
    finally:
        await gateway.registry.wait_idle(5)
        await gateway.aclose()


async def test_reserve_route_registered_same_way(sessionmaker, material, run):
    await register(sessionmaker, material, sms.RESERVE_ROUTE)
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=completion(50, 10, model="gpt-6.1-sol"))

    gateway = Gateway(
        sessionmaker, DbSources(sessionmaker), transport=Upstream(handler).transport(), keys=material[0],
    )
    try:
        result = await gateway.chat(
            auth=auth_of(run, "llm.free"), run_token=run.run_token,
            raw_body=chat_body(sms.RESERVE_ROUTE.alias, max_tokens=256),
            idempotency_key=uuid.uuid4(), correlation_id="corr-l10-reserve",
        )
        assert isinstance(result, JsonResult)
        assert seen["url"] == "http://127.0.0.1:12082/v1/chat/completions"
        assert seen["body"]["model"] == "mango12/gpt-6.1-sol"
    finally:
        await gateway.registry.wait_idle(5)
        await gateway.aclose()


async def test_unavailable_bridge_is_explicit_no_silent_substitution(sessionmaker, material, run):
    registration = await register(sessionmaker, material, healthy=False)
    async with transaction(sessionmaker) as session:
        await sms.mark_route_health(session, registration, "transient", actor_id=ACTOR)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json=completion())

    gateway = Gateway(
        sessionmaker, DbSources(sessionmaker), transport=Upstream(handler).transport(), keys=material[0],
    )
    try:
        with pytest.raises(SwarmError) as caught:
            await gateway.chat(
                auth=auth_of(run, "llm.free"), run_token=run.run_token,
                raw_body=chat_body(sms.PRIMARY_ROUTE.alias),
                idempotency_key=uuid.uuid4(), correlation_id="corr-l10-down",
            )
        # известный алиас на cooldown — dependency_unavailable, а не not_found и не другой провайдер
        assert caught.value.code is ErrorCode.dependency_unavailable
        assert calls == []
        # мёртвые провайдеры не зарегистрированы и не выбираются даже как «запасные»
        for dead in ("mango11/claude-opus-5-5", "9aws/gpt-6.1-sol"):
            with pytest.raises(SwarmError) as dead_caught:
                await gateway.chat(
                    auth=auth_of(run, "llm.free"), run_token=run.run_token,
                    raw_body=chat_body(dead), idempotency_key=uuid.uuid4(), correlation_id="corr-dead",
                )
            assert dead_caught.value.code is ErrorCode.not_found
        assert calls == []
    finally:
        await gateway.registry.wait_idle(5)
        await gateway.aclose()


async def test_non_complete_bridge_outcome_is_replayed_as_a_fresh_request(sessionmaker, material, run):
    await register(sessionmaker, material)
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        if len(seen) == 1:
            # 200 без разбираемого JSON: шлюз честно settles unknown и поднимает dependency_unavailable.
            # Точный мост в этом случае держит sha256 тела — повтор того же body дал бы 409.
            return httpx.Response(200, content=b"not a json object", headers={"Content-Type": "application/json"})
        return httpx.Response(200, json=completion(120, 30, model="deepseek-v4.1-flash"))

    gateway = Gateway(
        sessionmaker, DbSources(sessionmaker), transport=Upstream(handler).transport(), keys=material[0],
    )

    async def no_wait(_seconds: float) -> None:
        return None

    try:
        text = await gateway_chat(
            gateway, auth=auth_of(run, "llm.free"), run_token=run.run_token,
            model=sms.PRIMARY_ROUTE.alias, max_tokens=256, sleep=no_wait,
        )([{"role": "user", "content": "вопрос"}])
        assert text
        assert len(seen) == 2
        assert seen[0] != seen[1]  # replay — новый запрос, а не повторно отправленное тело
    finally:
        await gateway.registry.wait_idle(5)
        await gateway.aclose()


async def test_role_overrides_use_working_alias(sessionmaker, material):
    await register(sessionmaker, material)
    owner_id = uuid.uuid4()
    async with transaction(sessionmaker) as session:
        settings = await sms.apply_role_aliases(
            session, sms.PRIMARY_ROUTE.alias, roles=("researcher", "finder"), actor_id=owner_id,
        )
    assert settings.revision >= 1
    resolver = agent_model_settings.AgentModelResolver(
        sessionmaker, base_default=sms.PRIMARY_ROUTE.alias, strong_default=None, cache_seconds=0,
    )
    assert await resolver.resolve("researcher", False) == "own/deepseek-4.1-flash"
    assert await resolver.resolve("finder", True) == "own/deepseek-4.1-flash"


async def test_role_overrides_reject_unregistered_alias(sessionmaker, material):
    owner_id = uuid.uuid4()
    with pytest.raises(SwarmError) as caught:
        async with transaction(sessionmaker) as session:
            await sms.apply_role_aliases(
                session, sms.RESERVE_ROUTE.alias, roles=("researcher",), actor_id=owner_id,
            )
    assert caught.value.code is ErrorCode.validation_error


async def test_no_plaintext_secret_in_database(sessionmaker, material, owner_sessionmaker):
    await register(sessionmaker, material)
    await register(sessionmaker, material, sms.RESERVE_ROUTE, secret=SECRET + "-reserve")
    chunks = []
    async with transaction(owner_sessionmaker) as session:
        for table in ("credential_audit", "credentials", "sources", "source_models", "agent_model_settings"):
            rows = (await session.execute(text(f"SELECT t::text FROM {table} t"))).all()
            chunks.extend(row[0] for row in rows)
    dump = "\n".join(chunks)
    assert SECRET not in dump
    assert SECRET + "-reserve" not in dump
