"""L8-QUOTA-CLASS: квота и авторизация в шлюзе — не сетевые ошибки.

Квота не ретраится до reset_at и не крутит ключи внутри провайдера; авторизация не
перебирает ключи того же провайдера; переход возможен только на другой провайдер.
Синтетические вызовы (без пользовательских ходов) помечаются и не считаются
пользовательскими запросами при оценке расхода.
"""

import json
import os
import uuid

import httpx
import pytest
from test_gateway_breaker import expire_cooldown, failures_of, state_of
from test_gateway_db_sources import call, live_source, refused

from swarmdeck.core.crypto import CryptoKeyRing
from swarmdeck.gateway.db_sources import DbSources
from swarmdeck.gateway.models import Secret, SourceConfig, StaticSources
from swarmdeck.gateway.relay import Gateway, JsonResult
from swarmdeck.testing.gateway import Upstream, chat_body, completion, free_spec, snapshot
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode

pytestmark = pytest.mark.pg

FREE = {"caps": ("llm.free",), "paid": False, "free_confirmed": True}
QUOTA_BODY = {"error": {"code": "insufficient_quota", "message": "You exceeded your current quota"}}
AUTH_BODY = {"error": {"message": "Incorrect API key provided", "type": "invalid_request_error"}}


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


def gateway(sessionmaker, material, upstream, **kw):
    return Gateway(sessionmaker, DbSources(sessionmaker), transport=upstream.transport(), keys=material[0], **kw)


def quota_upstream(status=429, **headers):
    return Upstream(handler=lambda request: httpx.Response(status, json=QUOTA_BODY, headers=headers))


# ---- квота ждёт reset и не ретраится -------------------------------------------------------------------


async def test_quota_429_opens_the_breaker_until_reset_and_is_not_retried_before_it(sessionmaker, owner_sessionmaker, material, run):
    source, _, _ = await live_source(sessionmaker, material, prices=("0", "0"), **FREE)
    upstream = quota_upstream(**{"Retry-After": "120"})
    gw = gateway(sessionmaker, material, upstream)
    exc = await refused(gw, run, ErrorCode.rate_limited, caps=("llm.free",))
    assert any(fe.code == "quota_exhausted" for fe in exc.field_errors)
    assert exc.retry_after_ms == 120_000  # reset назван провайдером — ждём именно его
    await gw.registry.wait_idle(5)
    breaker, health, left, _ = await state_of(owner_sessionmaker, source)
    assert (breaker, health) == ("open", "healthy") and 100 < left <= 120  # ключ жив, квота ждёт сброса

    before = upstream.sent
    await refused(gw, run, ErrorCode.dependency_unavailable, caps=("llm.free",))
    assert upstream.sent == before  # до reset — ни одной повторной попытки

    await expire_cooldown(owner_sessionmaker, source)
    healthy = Upstream()
    assert isinstance(await call(gateway(sessionmaker, material, healthy), run, caps=("llm.free",)), JsonResult)
    assert healthy.sent == 1  # после reset проба проходит


async def test_quota_without_reset_uses_capped_exponential_backoff(sessionmaker, owner_sessionmaker, material, run):
    source, _, _ = await live_source(sessionmaker, material, prices=("0", "0"), **FREE)
    gw = gateway(sessionmaker, material, quota_upstream())
    exc = await refused(gw, run, ErrorCode.rate_limited, caps=("llm.free",))
    assert exc.retry_after_ms is None  # провайдер не назвал reset — бэкофф, а не выдуманный reset
    await gw.registry.wait_idle(5)
    breaker, health, left, _ = await state_of(owner_sessionmaker, source)
    assert breaker == "open" and health == "healthy"
    assert 0 < left <= 600 * 1.15 + 1  # потолок бэкоффа (600 с) с детерминированным jitter
    assert await failures_of(owner_sessionmaker, source) == 1


async def test_quota_does_not_rotate_keys_inside_the_same_provider(sessionmaker, material, run):
    made = [await live_source(sessionmaker, material, prices=("0", "0"), provider="synthetic", **FREE) for _ in range(3)]
    made.sort(key=lambda item: item[0].source_id)
    keys = [secret for _, _, secret in made]
    hits: list[str] = []

    def handler(request):
        key = request.headers["authorization"].removeprefix("Bearer ")
        hits.append(key)
        return httpx.Response(429, json=QUOTA_BODY)

    gw = gateway(sessionmaker, material, Upstream(handler=handler))
    exc = await refused(gw, run, ErrorCode.rate_limited, caps=("llm.free",))
    assert any(fe.code == "quota_exhausted" for fe in exc.field_errors)
    assert hits == [keys[0]]  # два других ключа того же провайдера не тронуты


# ---- квота/авторизация уводят на другой провайдер --------------------------------------------------------


def static_source(int_id: int, provider: str, key: str) -> SourceConfig:
    return SourceConfig(
        source_id=uuid.UUID(int=int_id), revision=1, price_revision=1, name=provider,
        base_url=f"https://{provider}.invalid/v1", api_key=Secret(key), account_ref=f"{provider}:label",
        models={"m": free_spec("m")},
    )


def static_gateway(sessionmaker, sources, plan):
    hits: list[str] = []

    def handler(request):
        key = request.headers["authorization"].removeprefix("Bearer ")
        hits.append(key)
        status, body = plan[key]
        if status is None:
            return httpx.Response(200, json=completion())
        return httpx.Response(status, json=body)

    upstream = Upstream(handler=handler)
    return Gateway(sessionmaker, StaticSources(*sources), transport=upstream.transport()), hits


@pytest.mark.parametrize(
    ("status", "body", "marker"),
    [
        (429, QUOTA_BODY, "quota_exhausted"),
        (402, {"error": "payment required"}, "quota_exhausted"),
        (403, AUTH_BODY, "auth_invalid"),
        (401, {"error": "unauthorized"}, "auth_invalid"),
    ],
)
async def test_quota_and_auth_skip_the_whole_provider_and_reach_another_one(sessionmaker, material, run, status, body, marker):
    a = static_source(0xA1, "prov-a", "key-a1")
    b = static_source(0xA2, "prov-a", "key-a2")  # другой ключ того же провайдера
    c = static_source(0xB1, "prov-b", "key-b1")
    gw, hits = static_gateway(sessionmaker, [a, b, c], {"key-a1": (status, body), "key-a2": (status, body), "key-b1": (None, None)})
    assert isinstance(await call(gw, run, chat_body("m"), caps=("llm.free",)), JsonResult)
    assert hits == ["key-a1", "key-b1"]  # key-a2 не тронут: переход только на другой провайдер


async def test_auth_invalid_403_marks_the_key_dead(sessionmaker, owner_sessionmaker, material, run):
    source, _, _ = await live_source(sessionmaker, material, prices=("0", "0"), **FREE)
    upstream = Upstream(handler=lambda request: httpx.Response(403, json=AUTH_BODY))
    gw = gateway(sessionmaker, material, upstream)
    exc = await refused(gw, run, ErrorCode.dependency_unavailable, caps=("llm.free",))
    assert any(fe.code == "auth_invalid" for fe in exc.field_errors)
    await gw.registry.wait_idle(5)
    breaker, health, _, _ = await state_of(owner_sessionmaker, source)
    assert (breaker, health) == ("open", "dead")


# ---- синтетические вызовы не считаются пользовательскими запросами ---------------------------------------


async def test_synthetic_only_call_is_marked_and_user_call_is_not(sessionmaker, material, run):
    await live_source(sessionmaker, material, prices=("0", "0"), **FREE)
    gw = gateway(sessionmaker, material, Upstream())

    synthetic = json.dumps(
        {"model": "m", "messages": [{"role": "system", "content": "служебное"}, {"role": "tool", "content": "вложение", "tool_call_id": "c1"}]}
    ).encode()
    assert isinstance(await call(gw, run, synthetic, caps=("llm.free",)), JsonResult)
    assert isinstance(await call(gw, run, chat_body("m"), caps=("llm.free",)), JsonResult)
    await gw.registry.wait_idle(5)
    snap = await snapshot(sessionmaker)
    events = [e for e in snap["events"] if e.entry_kind == "attempt_final"]
    assert len(events) == 2
    assert "synthetic_request" in events[0].meta["limitations"]
    assert "synthetic_request" not in events[1].meta["limitations"]
    # учёт денег при этом не пропускается: оба вызова учтены как успешные бесплатные
    assert [e.outcome for e in events] == ["success", "success"]
