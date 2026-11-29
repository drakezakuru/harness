"""GW-02: исходы вызовов меняют breaker/health источника; после cooldown пробуется один запрос (half-open, общий CAS-lease)."""

import asyncio
import os
import uuid

import httpx
import pytest
from sqlalchemy import select, text
from test_gateway_db_sources import (  # noqa: F401
    call,
    gateway_of,
    live_source,
    refused,
)

from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.core.db import transaction
from swarmdeck.core.models.credentials import CredentialAuditRow, SourceRow
from swarmdeck.gateway.db_sources import DbSources
from swarmdeck.gateway.relay import JsonResult
from swarmdeck.services import sources
from swarmdeck.testing.gateway import (
    DONE,
    SSE_HEADERS,
    Upstream,
    auth_of,
    chat_body,
    sse_delta,
    sse_usage,
)
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode

pytestmark = pytest.mark.pg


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


async def state_of(owner_sessionmaker, source):
    async with transaction(owner_sessionmaker) as session:
        row = await session.get(SourceRow, uuid.UUID(source.source_id), populate_existing=True)
        left = (await session.execute(text("SELECT extract(epoch FROM retry_at - now()) FROM sources WHERE source_id = :s"), {"s": row.source_id})).scalar()
        return row.breaker, row.health, left, row.revision


async def expire_cooldown(owner_sessionmaker, source):
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE sources SET retry_at = now() - interval '1 second' WHERE source_id = :s"), {"s": uuid.UUID(source.source_id)})


async def arm(owner_sessionmaker, source, failures=sources.TRANSIENT_FAILURE_THRESHOLD - 1):
    """Источник уже накопил сбои: следующий transient доходит до порога."""
    async with transaction(owner_sessionmaker) as session:
        await session.execute(text("UPDATE sources SET consecutive_failures = :n WHERE source_id = :s"), {"n": failures, "s": uuid.UUID(source.source_id)})


async def failures_of(owner_sessionmaker, source):
    async with transaction(owner_sessionmaker) as session:
        return await session.scalar(text("SELECT consecutive_failures FROM sources WHERE source_id = :s"), {"s": uuid.UUID(source.source_id)})


def status_upstream(status, **headers):
    return Upstream(handler=lambda request: httpx.Response(status, json={"error": "x"}, headers=headers))


async def test_429_opens_the_breaker_until_the_clamped_retry_after_and_the_source_is_not_called_again(sessionmaker, owner_sessionmaker, material, run):
    source, _, _ = await live_source(sessionmaker, material)
    upstream = status_upstream(429, **{"Retry-After": "120"})
    gateway = gateway_of(sessionmaker, material, upstream)
    await refused(gateway, run, ErrorCode.rate_limited)
    await gateway.registry.wait_idle(5)
    breaker, health, left, revision = await state_of(owner_sessionmaker, source)
    assert (breaker, health) == ("open", "healthy") and 100 < left <= 120
    assert revision == int(source.revision)  # рабочее состояние не меняет ревизию конфигурации

    before = upstream.sent
    await refused(gateway, run, ErrorCode.dependency_unavailable)  # open-источник исключён из кандидатов
    assert upstream.sent == before


async def test_after_the_cooldown_one_probe_request_goes_through_and_success_closes_the_breaker(sessionmaker, owner_sessionmaker, material, run):
    source, _, _ = await live_source(sessionmaker, material)
    failing = status_upstream(503)
    await arm(owner_sessionmaker, source)
    await refused(gateway_of(sessionmaker, material, failing), run, ErrorCode.dependency_unavailable)
    assert (await state_of(owner_sessionmaker, source))[0] == "open"
    await expire_cooldown(owner_sessionmaker, source)

    healthy = Upstream()
    gateway = gateway_of(sessionmaker, material, healthy)
    result = await call(gateway, run)
    await gateway.registry.wait_idle(5)
    assert isinstance(result, JsonResult) and healthy.sent == 1
    assert (await state_of(owner_sessionmaker, source))[:2] == ("closed", "healthy")


async def test_a_failed_probe_reopens_the_breaker_and_only_one_concurrent_request_wins_the_probe(sessionmaker, owner_sessionmaker, material, run):
    source, _, _ = await live_source(sessionmaker, material)
    await arm(owner_sessionmaker, source)
    await refused(gateway_of(sessionmaker, material, status_upstream(500)), run, ErrorCode.dependency_unavailable)
    await expire_cooldown(owner_sessionmaker, source)

    resolver = DbSources(sessionmaker)
    wins = await asyncio.gather(*(resolver.claim_probe(uuid.UUID(source.source_id)) for _ in range(5)))
    assert sum(wins) == 1  # одна CAS-проба
    assert (await state_of(owner_sessionmaker, source))[0] == "half_open"
    other = gateway_of(sessionmaker, material, Upstream())
    await refused(other, run, ErrorCode.dependency_unavailable)  # проба занята — второй запрос источник не берёт

    async with transaction(owner_sessionmaker) as session:  # держатель пробы пропал: lease истекает
        await session.execute(text("UPDATE sources SET updated_at = now() - interval '3 minutes' WHERE source_id = :s"), {"s": uuid.UUID(source.source_id)})
    failing = status_upstream(502)
    await refused(gateway_of(sessionmaker, material, failing), run, ErrorCode.dependency_unavailable)
    assert failing.sent == 1
    assert (await state_of(owner_sessionmaker, source))[0] == "open"


async def test_401_marks_the_key_dead_but_403_and_validation_errors_do_not(sessionmaker, owner_sessionmaker, material, run):
    forbidden, _, _ = await live_source(sessionmaker, material, alias="m")
    await refused(gateway_of(sessionmaker, material, status_upstream(403)), run, ErrorCode.dependency_unavailable)
    assert (await state_of(owner_sessionmaker, forbidden))[:2] == ("closed", "healthy")  # geo/policy — не мёртвый ключ

    rejected, _, _ = await live_source(sessionmaker, material, alias="v")
    from swarmdeck.testing.gateway import chat_body

    await refused(gateway_of(sessionmaker, material, status_upstream(422)), run, ErrorCode.validation_error, chat_body("v"))
    assert (await state_of(owner_sessionmaker, rejected))[:2] == ("closed", "healthy")

    dead, _, _ = await live_source(sessionmaker, material, alias="d")
    await refused(gateway_of(sessionmaker, material, status_upstream(401)), run, ErrorCode.dependency_unavailable, chat_body("d"))
    assert (await state_of(owner_sessionmaker, dead))[:2] == ("open", "dead")
    await expire_cooldown(owner_sessionmaker, dead)
    await refused(gateway_of(sessionmaker, material, Upstream()), run, ErrorCode.dependency_unavailable, chat_body("d"))  # мёртвый не пробуется


async def test_transport_errors_open_the_breaker_and_state_changes_are_audited_without_touching_the_manual_switch(sessionmaker, owner_sessionmaker, material, run):
    source, _, _ = await live_source(sessionmaker, material)

    def boom(request):
        raise httpx.ConnectError("нет связи")

    await arm(owner_sessionmaker, source)
    await refused(gateway_of(sessionmaker, material, Upstream(handler=boom)), run, ErrorCode.dependency_unavailable)
    breaker, health, _, _ = await state_of(owner_sessionmaker, source)
    assert breaker == "open"
    async with transaction(owner_sessionmaker) as session:
        row = await session.get(SourceRow, uuid.UUID(source.source_id), populate_existing=True)
        actions = list(await session.scalars(select(CredentialAuditRow.action).where(CredentialAuditRow.source_id == row.source_id)))
    assert row.manual_enabled is True and "source_call_transient" in actions


async def test_transient_failures_open_the_breaker_only_at_the_threshold_and_success_resets_the_counter(sessionmaker, owner_sessionmaker, material, run):
    source, _, _ = await live_source(sessionmaker, material)
    failing = gateway_of(sessionmaker, material, status_upstream(503))
    for done in range(1, sources.TRANSIENT_FAILURE_THRESHOLD):
        await refused(failing, run, ErrorCode.dependency_unavailable)
        await failing.registry.wait_idle(5)
        assert (await state_of(owner_sessionmaker, source))[0] == "closed" and await failures_of(owner_sessionmaker, source) == done
    await call_ok_between(sessionmaker, owner_sessionmaker, material, run, source)

    for _ in range(sources.TRANSIENT_FAILURE_THRESHOLD):
        await refused(failing, run, ErrorCode.dependency_unavailable)
        await failing.registry.wait_idle(5)
    assert (await state_of(owner_sessionmaker, source))[0] == "open"
    async with transaction(owner_sessionmaker) as session:
        actions = list(await session.scalars(select(CredentialAuditRow.action).where(CredentialAuditRow.source_id == uuid.UUID(source.source_id))))
    assert actions.count("source_call_transient") == 1 and "source_call_success" not in actions  # счётчик без аудита, только переход


async def call_ok_between(sessionmaker, owner_sessionmaker, material, run, source):
    healthy = gateway_of(sessionmaker, material, Upstream())
    assert isinstance(await call(healthy, run), JsonResult)
    await healthy.registry.wait_idle(5)
    assert await failures_of(owner_sessionmaker, source) == 0 and (await state_of(owner_sessionmaker, source))[0] == "closed"


async def test_a_resolver_without_health_accounting_is_unaffected(sessionmaker, material):
    from swarmdeck.gateway.models import StaticSources

    assert not hasattr(StaticSources(), "claim_probe") and sources.CallOutcome.success.value == "success"


async def test_a_request_timeout_408_is_a_source_failure_for_the_breaker_like_a_5xx(sessionmaker, owner_sessionmaker, material, run):
    source, _, _ = await live_source(sessionmaker, material)
    await arm(owner_sessionmaker, source)
    await refused(gateway_of(sessionmaker, material, status_upstream(408)), run, ErrorCode.dependency_unavailable)
    assert (await state_of(owner_sessionmaker, source))[0] == "open"


async def stream_through(gateway, run):
    result = await gateway.chat(
        auth=auth_of(run, "llm.paid", "llm.free"), run_token=run.run_token, raw_body=chat_body("m", stream=True),
        idempotency_key=uuid.uuid4(), correlation_id="corr-db",
    )
    chunks = [chunk async for chunk in result.iterator]
    await gateway.registry.wait_idle(5)
    return chunks


async def test_a_stream_the_source_cuts_after_the_first_chunk_counts_against_the_breaker(sessionmaker, owner_sessionmaker, material, run):
    source, _, _ = await live_source(sessionmaker, material)
    await arm(owner_sessionmaker, source)

    async def cut():
        yield sse_delta("при")
        raise httpx.ReadError("обрыв")

    gateway = gateway_of(sessionmaker, material, Upstream(handler=lambda request: httpx.Response(200, headers=SSE_HEADERS, content=cut())))
    await stream_through(gateway, run)
    assert (await state_of(owner_sessionmaker, source))[0] == "open"  # раньше успех записывался на первом куске, и такой источник выглядел здоровым


async def test_a_stream_read_to_done_is_a_success_for_the_source_and_resets_the_failure_counter(sessionmaker, owner_sessionmaker, material, run):
    source, _, _ = await live_source(sessionmaker, material)
    await arm(owner_sessionmaker, source, failures=1)
    done = [sse_delta("при"), sse_usage(100, 20), DONE]
    gateway = gateway_of(sessionmaker, material, Upstream(handler=lambda request: httpx.Response(200, headers=SSE_HEADERS, content=b"".join(done))))
    assert b"".join(await stream_through(gateway, run)) == b"".join(done)
    assert await failures_of(owner_sessionmaker, source) == 0 and (await state_of(owner_sessionmaker, source))[0] == "closed"
