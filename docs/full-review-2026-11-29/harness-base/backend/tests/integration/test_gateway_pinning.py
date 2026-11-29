"""Шлюз закрепляет проверенный IP источника (→ B38): имя разрешается один раз до dispatch, соединение идёт на этот
адрес, Host и SNI сохраняют имя. Отказ границы — до dispatch: ничего не отправлено, резерв освобождён.
DNS и источник подставные: настоящей сети нет."""

import uuid

import httpx
import pytest

from swarmdeck.gateway.models import StaticSources
from swarmdeck.gateway.relay import Gateway
from swarmdeck.testing.gateway import (
    DONE,
    SOURCE_KEY,
    SSE_HEADERS,
    Upstream,
    auth_of,
    chat_body,
    free_spec,
    paid_spec,
    snapshot,
    source_of,
    sse_delta,
    sse_usage,
)
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg

PUBLIC = "93.184.216.34"
HOST = "models.pinned.example"


class FakeResolver:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    async def resolve(self, host):
        self.calls.append(host)
        if isinstance(self.answer, Exception):
            raise self.answer
        return list(self.answer)


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


@pytest.fixture
async def make_gateway(sessionmaker):
    gateways: list[Gateway] = []

    def factory(upstream: Upstream, resolver, *specs, base_url=f"https://{HOST}/v1", **kw) -> Gateway:
        gateway = Gateway(
            sessionmaker,
            StaticSources(source_of(*specs, base_url=base_url)),
            transport=upstream.transport(),
            resolver=resolver,
            **kw,
        )
        gateways.append(gateway)
        return gateway

    yield factory
    for gateway in gateways:
        await gateway.registry.wait_idle(5)
        await gateway.aclose()


@pytest.fixture
async def run(sessionmaker):
    return await start_run(sessionmaker, capabilities=("llm.paid", "llm.free"))


async def call(gateway, run, body=None):
    return await gateway.chat(
        auth=auth_of(run, "llm.paid", "llm.free"), run_token=run.run_token, raw_body=body or chat_body(),
        idempotency_key=uuid.uuid4(), correlation_id="corr-pin",
    )


async def test_the_request_goes_to_the_validated_ip_with_the_original_host_and_sni(make_gateway, run):
    resolver, upstream = FakeResolver([PUBLIC]), Upstream()
    await call(make_gateway(upstream, resolver, paid_spec()), run)

    request = upstream.requests[0]
    assert request.url.host == PUBLIC and request.url.scheme == "https" and request.url.path == "/v1/chat/completions"
    assert request.headers["host"] == HOST and request.extensions["sni_hostname"] == HOST
    assert request.headers["authorization"] == f"Bearer {SOURCE_KEY}"
    assert resolver.calls == [HOST]  # второго неконтролируемого resolve нет


async def test_a_stream_is_pinned_the_same_way(make_gateway, run):
    upstream = Upstream(lambda _r: httpx.Response(
        200, headers=SSE_HEADERS, content=sse_delta("при") + sse_usage(100, 20) + DONE
    ))
    gateway = make_gateway(upstream, FakeResolver([PUBLIC]), paid_spec())
    result = await call(gateway, run, chat_body(stream=True))
    assert [chunk async for chunk in result.iterator]

    request = upstream.requests[0]
    assert request.url.host == PUBLIC and request.headers["host"] == HOST


async def test_a_plain_http_source_has_no_sni_and_an_ipv6_address_is_pinned(make_gateway, run):
    upstream = Upstream()
    gateway = make_gateway(
        upstream, FakeResolver(["2606:2800:220:1:248:1893:25c8:1946"]), paid_spec(), base_url=f"http://{HOST}/v1"
    )
    await call(gateway, run)

    request = upstream.requests[0]
    assert request.url.host == "2606:2800:220:1:248:1893:25c8:1946" and request.url.scheme == "http"
    assert "sni_hostname" not in request.extensions and request.headers["host"] == HOST


@pytest.mark.parametrize(
    "answer",
    [
        ["127.0.0.1"],
        ["10.1.2.3"],
        ["169.254.169.254"],
        ["::1"],
        [PUBLIC, "192.168.0.7"],  # один запрещённый адрес в наборе отвергает весь набор
        [],
        OSError("dns down"),
    ],
)
async def test_a_source_that_resolves_to_a_forbidden_or_unknown_address_is_refused_before_dispatch(
    make_gateway, run, owner_sessionmaker, answer
):
    upstream = Upstream()
    gateway = make_gateway(upstream, FakeResolver(answer), paid_spec())
    with pytest.raises(SwarmError) as caught:
        await call(gateway, run)

    error = caught.value
    assert error.code is ErrorCode.dependency_unavailable and error.operation_id is not None
    assert upstream.sent == 0
    state = await snapshot(owner_sessionmaker)
    (operation,), (attempt,), (reservation,) = state["operations"], state["attempts"], state["reservations"]
    assert (operation.state, attempt.outcome, attempt.sent, reservation.state) == ("failed", "error", "no", "released")
    assert gateway.registry.pending_refs() == []
    rendered = repr(error) + str(error.to_dict() if hasattr(error, "to_dict") else error)
    assert HOST not in rendered and "127.0.0.1" not in rendered and "169.254" not in rendered  # причина наружу не выходит


async def test_a_free_call_is_refused_the_same_way(make_gateway, run, owner_sessionmaker):
    upstream = Upstream()
    gateway = make_gateway(upstream, FakeResolver(["10.0.0.9"]), free_spec())
    with pytest.raises(SwarmError) as caught:
        await call(gateway, run, chat_body(model="free-m"))

    assert caught.value.code is ErrorCode.dependency_unavailable and upstream.sent == 0
    (operation,) = (await snapshot(owner_sessionmaker))["operations"]
    assert operation.state == "failed"


async def test_rebinding_between_calls_is_caught_because_every_call_resolves_afresh(make_gateway, run):
    resolver, upstream = FakeResolver([PUBLIC]), Upstream()
    gateway = make_gateway(upstream, resolver, paid_spec())
    await call(gateway, run)

    resolver.answer = ["127.0.0.1"]  # имя «переехало» на loopback
    with pytest.raises(SwarmError) as caught:
        await call(gateway, run)
    assert caught.value.code is ErrorCode.dependency_unavailable
    assert upstream.sent == 1 and resolver.calls == [HOST, HOST]


async def test_the_production_path_without_an_injected_transport_pins_by_default(sessionmaker):
    gateway = Gateway(sessionmaker, StaticSources(source_of(paid_spec())))
    try:
        assert gateway._resolver is not None
    finally:
        await gateway.aclose()


async def test_the_local_stand_switch_is_explicit(sessionmaker):
    stand = Gateway(sessionmaker, StaticSources(source_of(paid_spec())), pin_endpoints=False)
    injected = Gateway(sessionmaker, StaticSources(source_of(paid_spec())), transport=Upstream().transport())
    try:
        assert stand._resolver is None and injected._resolver is None
    finally:
        await stand.aclose()
        await injected.aclose()
