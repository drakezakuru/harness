"""Шлюз на источниках из базы (домен ключей C18): выбор маршрута, секрет только в dispatch и с аудитом, ревизии,
пределы моделей. Ключи синтетические, источник — MockTransport."""

import os
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select, text

from swarmdeck.api.app import create_app
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import CredentialAuditRow, CredentialRow, SourceRow
from swarmdeck.core.models.usage import UsageSettlement
from swarmdeck.gateway.db_sources import DbSources
from swarmdeck.gateway.relay import Gateway, JsonResult
from swarmdeck.services import credentials, source_models, sources, usage
from swarmdeck.testing.gateway import Upstream, auth_of, chat_body, snapshot
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

ACTOR = "owner-test"
BASE = "https://gateway.example/v1"


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
def material():
    master, hmac_key = os.urandom(32), os.urandom(32)
    while master == hmac_key:
        hmac_key = os.urandom(32)
    return CryptoKeyRing({1: master}, 1), hmac_key


@pytest.fixture
async def run(sessionmaker):
    return await start_run(sessionmaker, capabilities=("llm.paid", "llm.free"))


async def live_source(
    sessionmaker, material, *, alias="m", caps=("llm.paid",), prices=None, paid=True, free_confirmed=False,
    source_health="healthy", source_enabled=True, credential_health="healthy", credential_enabled=True,
    protocol="openai_chat", expires_at=None, secret=None, upstream_model=None, cap=4096, default=256,
    provider="synthetic",
):
    """Ключ, источник и модель в базе — через те же сервисы, что и у владельца."""
    secret = secret or "synthetic-" + os.urandom(24).hex()
    if prices is None:  # подтверждённо бесплатная модель не может стоять на источнике с положительным тарифом (см. set_source_model)
        prices = ("0", "0") if free_confirmed else ("2", "10")
    keys, hmac_key = material
    async with transaction(sessionmaker) as session:
        credential = await credentials.ingest_credential(
            session, provider=provider, kind="api_key", label=f"label-{uuid.uuid4().hex[:8]}", secret=secret,
            master_keys=keys, hmac_key=hmac_key, actor_id=ACTOR, owner_authorized=True, expires_at=expires_at,
        )
        if credential_enabled:
            credential = await credentials.set_manual_enabled(
                session, credential.credential_id, True, expected_revision=credential.revision,
                actor_id=ACTOR, owner_authorized=True,
            )
        if credential_health != "unverified":
            credential = await credentials.record_check_result(
                session, credential.credential_id, credential_health, actor_id=ACTOR
            )
        source = await sources.create_source(
            session, credential_id=credential.credential_id, kind="provider", base_url=BASE,
            endpoint_policy_id=uuid.uuid4(), protocol=protocol, model_aliases=[alias], capabilities=list(caps),
            actor_id=ACTOR, owner_authorized=True,
            input_price_usd_per_million=prices[0], output_price_usd_per_million=prices[1],
        )
        if source_enabled:
            source = await sources.set_source_manual_enabled(
                session, source.source_id, True, expected_revision=source.revision, actor_id=ACTOR, owner_authorized=True
            )
        if source_health != "unverified":
            source = await sources.update_source_health(
                session, source.source_id, source_health, expected_revision=source.revision, actor_id=ACTOR
            )
        source = await source_models.set_source_model(
            session, source.source_id, expected_revision=source.revision, alias=alias,
            upstream_model=upstream_model or f"vendor/{alias}", max_output_cap=cap, default_max_output=default,
            actor_id=ACTOR, owner_authorized=True, paid=paid, free_confirmed=free_confirmed,
        )
    return source, credential, secret


def gateway_of(sessionmaker, material, upstream, **kw):
    return Gateway(sessionmaker, DbSources(sessionmaker), transport=upstream.transport(), keys=material[0], **kw)


async def call(gateway, run, body=None, *, caps=("llm.paid", "llm.free")):
    return await gateway.chat(
        auth=auth_of(run, *caps), run_token=run.run_token, raw_body=body or chat_body("m"),
        idempotency_key=uuid.uuid4(), correlation_id="corr-db",
    )


async def refused(gateway, run, code, body=None, **kw):
    with pytest.raises(SwarmError) as caught:
        await call(gateway, run, body, **kw)
    assert caught.value.code is code, caught.value
    return caught.value


async def dump_database_text(owner_sessionmaker) -> str:
    """Все строки интересующих таблиц одним текстом: по нему проверяется, что открытого секрета нигде нет."""
    chunks = []
    async with transaction(owner_sessionmaker) as session:
        for table in ("credential_audit", "credentials", "sources", "source_models", "external_operations",
                      "operation_attempts", "usage_events", "outbox_events", "budget_reservations"):
            rows = (await session.execute(text(f"SELECT t::text FROM {table} t"))).all()
            chunks.extend(row[0] for row in rows)
    return "\n".join(chunks)


async def test_a_call_through_a_db_source_sends_only_the_decrypted_key_and_audits_the_read_and_stores_no_plaintext(
    sessionmaker, owner_sessionmaker, material, run
):
    source, credential, secret = await live_source(sessionmaker, material, upstream_model="vendor/real-model")
    upstream = Upstream()
    gateway = gateway_of(sessionmaker, material, upstream)
    result = await call(gateway, run)
    await gateway.registry.wait_idle(5)

    assert isinstance(result, JsonResult) and result.status == 200
    request = upstream.requests[0]
    assert str(request.url) == f"{BASE}/chat/completions"
    assert request.headers["authorization"] == f"Bearer {secret}" and run.run_token not in repr(dict(request.headers))
    body = upstream.last_json()
    assert body["model"] == "vendor/real-model" and body["max_tokens"] == 256  # предел по умолчанию — из базы

    state = await snapshot(owner_sessionmaker)
    operation, attempt, reservation, event = (state[k][0] for k in ("operations", "attempts", "reservations", "events"))
    assert (operation.state, reservation.state) == ("succeeded", "settled")
    assert event.service == "synthetic" and event.source_id == uuid.UUID(source.source_id)
    assert attempt.source_revision == int(source.revision)
    async with transaction(owner_sessionmaker) as session:
        pinned_price = (await session.get(SourceRow, uuid.UUID(source.source_id))).price_revision
    assert (reservation.source_revision, reservation.price_revision) == (int(source.revision), pinned_price)

    async with transaction(owner_sessionmaker) as session:
        audits = list(await session.scalars(select(CredentialAuditRow).where(CredentialAuditRow.action == "secret_read")))
    assert len(audits) == 1
    audit = audits[0]
    assert (audit.purpose, audit.context_kind, audit.outcome) == ("task", "gateway", "success")
    assert (audit.operation_id, audit.run_id) == (operation.operation_id, uuid.UUID(run.run_id))
    assert (audit.credential_revision, audit.source_id) == (int(credential.revision), uuid.UUID(source.source_id))

    assert secret not in await dump_database_text(owner_sessionmaker)  # открытого ключа нет ни в одной таблице


async def test_the_resolver_returns_only_eligible_sources_confirmed_free_first(sessionmaker, material):
    paid, _, _ = await live_source(sessionmaker, material, caps=("llm.paid",))
    free, _, _ = await live_source(sessionmaker, material, caps=("llm.free",), prices=("0", "0"), paid=False, free_confirmed=True)
    await live_source(sessionmaker, material, source_enabled=False)
    await live_source(sessionmaker, material, source_health="dead")
    await live_source(sessionmaker, material, source_health="unverified")
    await live_source(sessionmaker, material, credential_enabled=False)
    await live_source(sessionmaker, material, credential_health="dead")
    await live_source(sessionmaker, material, expires_at=datetime.now(UTC) + timedelta(seconds=2))
    await live_source(sessionmaker, material, protocol="anthropic_messages")
    await live_source(sessionmaker, material, caps=("tools.fetch",))  # не модельный источник
    await live_source(sessionmaker, material, alias="other")

    async with transaction(sessionmaker) as session:
        await session.execute(text("SELECT pg_sleep(2.2)"))  # ключ с истёкшим сроком отсеивается сам
    found = await DbSources(sessionmaker).candidates("m")
    assert [str(c.source_id) for c in found] == [free.source_id, paid.source_id]
    assert all(c.api_key is None and c.credential is not None for c in found)  # секрета в конфигурации маршрута нет
    first = found[0].models["m"]
    assert (first.paid, first.free_confirmed, first.requires_reservation) == (False, True, False)
    assert found[1].models["m"].requires_reservation and found[1].name == "synthetic"
    assert [alias for alias, _ in await DbSources(sessionmaker).models()] == ["m", "other"]
    assert await DbSources(sessionmaker).candidates("absent") == []


async def test_a_model_is_free_only_when_both_the_model_and_the_source_say_so(sessionmaker, material):
    undeclared, _, _ = await live_source(sessionmaker, material, caps=("llm.paid",), paid=False, free_confirmed=True, prices=("0", "0"))
    [config] = await DbSources(sessionmaker).candidates("m")
    assert config.source_id == uuid.UUID(undeclared.source_id)
    assert config.models["m"].paid and config.models["m"].requires_reservation  # источник бесплатность не объявлял


async def test_a_source_that_never_declared_free_does_not_outrank_a_confirmed_free_one(sessionmaker, material):
    for _ in range(4):  # при равных ценах без этой проверки порядок решал бы случайный id источника
        await live_source(sessionmaker, material, caps=("llm.paid",), paid=False, free_confirmed=True, prices=("0", "0"))
    free, _, _ = await live_source(sessionmaker, material, caps=("llm.free",), paid=False, free_confirmed=True, prices=("0", "0"))
    found = await DbSources(sessionmaker).candidates("m")
    assert str(found[0].source_id) == free.source_id and not found[0].models["m"].requires_reservation


async def test_capabilities_decide_which_db_models_a_run_may_use(sessionmaker, material, run):
    await live_source(sessionmaker, material, alias="m", caps=("llm.paid",))
    await live_source(sessionmaker, material, alias="f", caps=("llm.free",), prices=("0", "0"), paid=False, free_confirmed=True)
    upstream = Upstream()
    gateway = gateway_of(sessionmaker, material, upstream)
    await refused(gateway, run, ErrorCode.forbidden, chat_body("m"), caps=("llm.free",))
    assert (await call(gateway, run, chat_body("f"), caps=("llm.free",))).status == 200
    assert upstream.sent == 1


async def test_a_secret_revoked_after_routing_is_never_sent_and_the_reservation_is_released(
    sessionmaker, owner_sessionmaker, material, run
):
    _, credential, secret = await live_source(sessionmaker, material)
    upstream = Upstream()
    resolver = DbSources(sessionmaker)
    gateway = Gateway(sessionmaker, resolver, transport=upstream.transport(), keys=material[0])
    real = resolver.candidates

    async def route_then_revoke(alias):
        found = await real(alias)
        async with transaction(sessionmaker) as session:  # владелец отзывает ключ между выбором маршрута и отправкой
            current = await credentials.get_credential(session, credential.credential_id)
            await credentials.delete_credential_secret(
                session, credential.credential_id, expected_revision=current.revision, actor_id=ACTOR, owner_authorized=True
            )
        return found

    resolver.candidates = route_then_revoke
    error = await refused(gateway, run, ErrorCode.dependency_unavailable)
    assert error.operation_id and secret not in repr(error)
    assert upstream.sent == 0
    state = await snapshot(owner_sessionmaker)
    operation, attempt, reservation = (state[k][0] for k in ("operations", "attempts", "reservations"))
    assert (operation.state, attempt.sent, reservation.state) == ("failed", "no", "released")
    async with transaction(owner_sessionmaker) as session:
        reads = (await session.execute(text("SELECT count(*) FROM credential_audit WHERE action = 'secret_read'"))).scalar_one()
    assert reads == 0  # чтение не состоялось, значит и аудита чтения нет


async def test_a_rotated_secret_version_makes_the_routed_pin_stale(sessionmaker, owner_sessionmaker, material, run):
    _, credential, _ = await live_source(sessionmaker, material)
    upstream = Upstream()
    resolver = DbSources(sessionmaker)
    gateway = Gateway(sessionmaker, resolver, transport=upstream.transport(), keys=material[0])
    real = resolver.candidates

    async def route_then_disable(alias):
        found = await real(alias)
        async with transaction(sessionmaker) as session:  # любая смена ревизии ключа делает закреплённый выбор устаревшим
            current = await credentials.get_credential(session, credential.credential_id)
            await credentials.set_manual_enabled(
                session, credential.credential_id, False, expected_revision=current.revision,
                actor_id=ACTOR, owner_authorized=True,
            )
        return found

    resolver.candidates = route_then_disable
    await refused(gateway, run, ErrorCode.dependency_unavailable)
    assert upstream.sent == 0
    assert await DbSources(sessionmaker).candidates("m") == []  # следующий вызов маршрут не найдёт


async def test_without_the_key_ring_a_db_source_cannot_dispatch_and_nothing_is_sent(sessionmaker, owner_sessionmaker, material, run):
    await live_source(sessionmaker, material)
    upstream = Upstream()
    gateway = Gateway(sessionmaker, DbSources(sessionmaker), transport=upstream.transport())  # keys не заданы
    await refused(gateway, run, ErrorCode.dependency_unavailable)
    other = Gateway(
        sessionmaker, DbSources(sessionmaker), transport=upstream.transport(),
        keys=CryptoKeyRing({1: os.urandom(32)}, 1),  # чужой мастер-ключ: расшифровка не удаётся
    )
    await refused(other, run, ErrorCode.dependency_unavailable)
    assert upstream.sent == 0
    state = await snapshot(owner_sessionmaker)
    assert [r.state for r in state["reservations"]] == ["released", "released"]


async def test_model_limits_from_the_database_bound_the_request(sessionmaker, material, run):
    await live_source(sessionmaker, material, cap=1000, default=100)
    upstream = Upstream()
    gateway = gateway_of(sessionmaker, material, upstream)
    await refused(gateway, run, ErrorCode.unsupported_feature, chat_body("m", max_tokens=1001))
    await call(gateway, run, chat_body("m", max_tokens=1000))
    assert upstream.last_json()["max_tokens"] == 1000
    await call(gateway, run)
    assert upstream.last_json()["max_tokens"] == 100


async def test_changing_a_model_bumps_both_revisions_and_new_calls_pin_the_new_ones(
    sessionmaker, owner_sessionmaker, material, run
):
    source, _, _ = await live_source(sessionmaker, material)
    gateway = gateway_of(sessionmaker, material, Upstream())
    await call(gateway, run)
    async with transaction(sessionmaker) as session:
        changed = await source_models.set_source_model(
            session, source.source_id, expected_revision=source.revision, alias="m", upstream_model="vendor/m2",
            max_output_cap=2048, default_max_output=64, actor_id=ACTOR, owner_authorized=True,
        )
    assert int(changed.revision) == int(source.revision) + 1
    await call(gateway, run)
    await gateway.registry.wait_idle(5)
    state = await snapshot(owner_sessionmaker)
    first, second = state["events"]
    assert (first.source_revision, second.source_revision) == (int(source.revision), int(changed.revision))
    assert second.price_revision == first.price_revision + 1


async def test_source_model_rules_are_enforced_by_the_service(sessionmaker, material):
    source, _, _ = await live_source(sessionmaker, material)

    async def attempt(expect: ErrorCode, **overrides):
        values = {
            "expected_revision": None, "alias": "m", "upstream_model": "vendor/m", "max_output_cap": 100,
            "default_max_output": 10, "actor_id": ACTOR, "owner_authorized": True,
        }
        values.update(overrides)
        async with transaction(sessionmaker) as session:
            current = await sources._source(session, uuid.UUID(source.source_id))
            values["expected_revision"] = values["expected_revision"] or current.revision
            with pytest.raises(SwarmError) as caught:
                await source_models.set_source_model(session, source.source_id, **values)
        assert caught.value.code is expect, (overrides, caught.value)

    await attempt(ErrorCode.forbidden, owner_authorized=False)
    await attempt(ErrorCode.validation_error, alias="not-declared")
    await attempt(ErrorCode.validation_error, default_max_output=101)
    await attempt(ErrorCode.validation_error, max_output_cap=0)
    await attempt(ErrorCode.validation_error, paid=True, free_confirmed=True)
    await attempt(ErrorCode.validation_error, fixed_fee_usd=-1)
    await attempt(ErrorCode.validation_error, upstream_model=" padded ")
    await attempt(ErrorCode.validation_error, max_output_cap=True)
    await attempt(ErrorCode.stale_revision, expected_revision=999)


async def test_the_model_list_over_http_comes_from_the_database_and_follows_capabilities(sessionmaker, material):
    await live_source(sessionmaker, material, alias="m", caps=("llm.paid",))
    await live_source(sessionmaker, material, alias="f", caps=("llm.free",), prices=("0", "0"), paid=False, free_confirmed=True)
    upstream = Upstream()
    gateway = gateway_of(sessionmaker, material, upstream)
    app = create_app(sessionmaker, FixedOwnerAuthenticator(uuid.UUID(int=3)), gateway=gateway)
    free_run = await start_run(sessionmaker, capabilities=("llm.free",))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        listed = await client.get("/v1/models", headers={"Authorization": f"Bearer {free_run.run_token}"})
        assert [m["id"] for m in listed.json()["data"]] == ["f"]
        assert "gateway.example" not in listed.text and "vendor/" not in listed.text


async def test_usage_is_attributed_to_the_key_by_provider_and_label_never_by_secret(sessionmaker, material, run):
    _, credential, secret = await live_source(sessionmaker, material, provider="openrouter")
    gateway = gateway_of(sessionmaker, material, Upstream())
    await call(gateway, run)
    await gateway.registry.wait_idle(5)
    async with transaction(sessionmaker) as session:
        label = (await session.get(CredentialRow, credential.credential_id)).label
        expected = f"openrouter:{label}"
        report = await usage.get_usage_report(session, range="24h", bucket="hour")
        row = (await session.scalars(select(UsageSettlement))).one()
    assert [a.account_ref for a in report.by_account] == [expected] and row.account_ref == expected
    assert str(row.credential_id) == str(credential.credential_id)
    assert secret not in expected


async def test_a_free_confirmed_model_cannot_sit_on_a_priced_source_and_prices_cannot_be_raised_under_it(sessionmaker, material):
    # «бесплатно» обходит резерв и пишет нулевую стоимость: при положительном тарифе это расход мимо бюджета
    source, _, _ = await live_source(sessionmaker, material, alias="priced", caps=("llm.free",), prices=("2", "10"), paid=True)
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as refused:
            await source_models.set_source_model(
                session, source.source_id, expected_revision=source.revision, alias="priced", upstream_model="vendor/priced",
                max_output_cap=4096, default_max_output=256, actor_id=ACTOR, owner_authorized=True, paid=False, free_confirmed=True,
            )
    assert refused.value.code is ErrorCode.validation_error and refused.value.field_errors[0].field == "free_confirmed"

    free, _, _ = await live_source(sessionmaker, material, alias="free", caps=("llm.free",), paid=False, free_confirmed=True)
    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as raised:
            await sources.update_source_prices(
                session, free.source_id, expected_revision=free.revision, actor_id=ACTOR, owner_authorized=True,
                input_price_usd_per_million="1", output_price_usd_per_million="2",
            )
        assert raised.value.code is ErrorCode.validation_error
        zero = await sources.update_source_prices(  # нулевой тариф бесплатной модели не противоречит
            session, free.source_id, expected_revision=free.revision, actor_id=ACTOR, owner_authorized=True,
            input_price_usd_per_million="0", output_price_usd_per_million="0",
        )
    assert zero.revision != free.revision

    async with transaction(sessionmaker) as session:
        with pytest.raises(SwarmError) as fee:
            await source_models.set_source_model(
                session, zero.source_id, expected_revision=zero.revision, alias="free", upstream_model="vendor/free",
                max_output_cap=4096, default_max_output=256, actor_id=ACTOR, owner_authorized=True, paid=False,
                free_confirmed=True, fixed_fee_usd="0.01",
            )
    assert fee.value.field_errors[0].field == "free_confirmed"


async def test_known_alias_ignores_disabled_source_or_key(sessionmaker, material):
    enabled, _, _ = await live_source(sessionmaker, material, alias="enabled")
    resolver = DbSources(sessionmaker)
    assert await resolver.known_alias("enabled") is True
    await live_source(sessionmaker, material, alias="source-off", source_enabled=False)
    assert await resolver.known_alias("source-off") is False
    await live_source(sessionmaker, material, alias="key-off", credential_enabled=False)
    assert await resolver.known_alias("key-off") is False
    assert enabled.source_id
