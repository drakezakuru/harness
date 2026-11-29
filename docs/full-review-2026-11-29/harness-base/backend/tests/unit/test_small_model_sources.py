"""L10-SMALL-MODEL: маршруты exact-мостов и живая проба генерации (без сети и без БД)."""

from __future__ import annotations

import json

import httpx
import pytest

from swarmdeck.gateway.bridge_probe import probe_generation
from swarmdeck.gateway.models import Secret
from swarmdeck.services import small_model_sources as sms
from swarmdeck.wire.errors import ErrorCode, SwarmError

PROBE_KEY = Secret("synthetic-probe-key-not-a-real-secret")


def test_default_routes_are_exact_and_loopback():
    assert sms.PRIMARY_ROUTE.alias == "own/deepseek-4.1-flash"
    assert sms.PRIMARY_ROUTE.upstream_model == "mango13/deepseek-v4.1-flash-1017"
    assert sms.PRIMARY_ROUTE.base_url == "http://127.0.0.1:12081/v1"
    assert sms.RESERVE_ROUTE.alias == "own/gpt-6.1-sol"
    assert sms.RESERVE_ROUTE.base_url == "http://127.0.0.1:12082/v1"
    assert sms.RESERVE_ROUTE.reserve is True
    for route in sms.ROUTES:
        sms.validate_route(route)


@pytest.mark.parametrize("upstream", ["mango11/claude-opus-5-5", "9aws/gpt-6.1-sol", "mango11/x", "9aws/y"])
def test_dead_providers_rejected(upstream):
    route = sms.BridgeRoute(
        alias="own/dead", upstream_model=upstream, base_url="http://127.0.0.1:12081/v1",
        provider="own-exact", label="dead",
    )
    with pytest.raises(SwarmError) as caught:
        sms.validate_route(route)
    assert caught.value.code is ErrorCode.validation_error
    assert any(e.field == "upstream_model" and e.code == "dead_provider" for e in caught.value.field_errors)


@pytest.mark.parametrize(
    "base_url",
    ["https://api.example/v1", "http://10.0.0.1:12081/v1", "http://127.0.0.1:9999/v1",
     "http://127.0.0.1:12081", "http://user:pass@127.0.0.1:12081/v1", "http://127.0.0.1:12081/v1?x=1"],
)
def test_non_bridge_base_url_rejected(base_url):
    route = sms.BridgeRoute(
        alias="own/x", upstream_model="mango13/deepseek-v4.1-flash-1017", base_url=base_url,
        provider="own-exact", label="x",
    )
    with pytest.raises(SwarmError) as caught:
        sms.validate_route(route)
    assert caught.value.code is ErrorCode.validation_error


def test_route_by_alias():
    assert sms.route_by_alias("own/deepseek-4.1-flash") is sms.PRIMARY_ROUTE
    assert sms.route_by_alias("own/gpt-6.1-sol") is sms.RESERVE_ROUTE
    with pytest.raises(SwarmError) as caught:
        sms.route_by_alias("mango11/claude-opus-5-5")
    assert caught.value.code is ErrorCode.not_found


def _transport(handler):
    return httpx.MockTransport(handler)


async def test_probe_ok_reports_status_time_and_model():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("Authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "model": "deepseek-v4.1-flash",
            "choices": [{"message": {"role": "assistant", "content": "работает"}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 2},
        })

    result = await probe_generation(
        "http://127.0.0.1:12081/v1", model="mango13/deepseek-v4.1-flash-1017",
        api_key=PROBE_KEY, client=httpx.AsyncClient(transport=_transport(handler)),
    )
    assert result.ok is True
    assert result.http_status == 200
    assert result.elapsed_ms is not None and result.elapsed_ms >= 0
    assert result.reported_model == "deepseek-v4.1-flash"
    assert result.reason == "ok"
    assert seen["url"] == "http://127.0.0.1:12081/v1/chat/completions"
    assert seen["auth"] == "Bearer synthetic-probe-key-not-a-real-secret"
    assert seen["body"]["model"] == "mango13/deepseek-v4.1-flash-1017"
    assert seen["body"]["stream"] is False


async def test_probe_budget_covers_reasoning_models():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={
            "model": "deepseek-v4-1-flash",
            "choices": [{"message": {
                "role": "assistant",
                "reasoning_content": "думаю над ответом " * 20,
                "content": "работает",
            }}],
        })

    result = await probe_generation(
        "http://127.0.0.1:12081/v1", model="mango13/deepseek-v4.1-flash-1017",
        api_key=PROBE_KEY, client=httpx.AsyncClient(transport=_transport(handler)),
    )
    assert seen["body"]["max_tokens"] >= 256
    assert result.ok is True
    assert result.reason == "ok"


async def test_probe_bodies_are_unique_per_call():
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(request.content)
        return httpx.Response(200, json={
            "model": "m", "choices": [{"message": {"role": "assistant", "content": "работает"}}],
        })

    client = httpx.AsyncClient(transport=_transport(handler))
    for _ in range(2):
        result = await probe_generation(
            "http://127.0.0.1:12081/v1", model="m", api_key=PROBE_KEY, client=client,
        )
        assert result.ok is True
    assert bodies[0] != bodies[1]


async def test_probe_http_error_is_explicit():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "unauthorized"})

    result = await probe_generation(
        "http://127.0.0.1:12081/v1", model="m", api_key=PROBE_KEY,
        client=httpx.AsyncClient(transport=_transport(handler)),
    )
    assert result.ok is False
    assert result.http_status == 401
    assert result.reason == "http_error"


async def test_probe_empty_content_not_ok():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"model": "m", "choices": [{"message": {"content": ""}}]})

    result = await probe_generation(
        "http://127.0.0.1:12082/v1", model="gpt-6.1-sol", api_key=PROBE_KEY,
        client=httpx.AsyncClient(transport=_transport(handler)),
    )
    assert result.ok is False
    assert result.reason == "empty_content"
    assert result.http_status == 200


async def test_probe_bad_response_not_ok():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not json")

    result = await probe_generation(
        "http://127.0.0.1:12082/v1", model="gpt-6.1-sol", api_key=PROBE_KEY,
        client=httpx.AsyncClient(transport=_transport(handler)),
    )
    assert result.ok is False
    assert result.reason == "bad_response"


async def test_probe_unavailable_is_explicit():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("нет соединения")

    result = await probe_generation(
        "http://127.0.0.1:12082/v1", model="gpt-6.1-sol", api_key=PROBE_KEY,
        client=httpx.AsyncClient(transport=_transport(handler)),
    )
    assert result.ok is False
    assert result.http_status is None
    assert result.reason == "unavailable"


async def test_probe_refuses_non_loopback_without_request():
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    result = await probe_generation(
        "https://api.example/v1", model="m", api_key=PROBE_KEY,
        client=httpx.AsyncClient(transport=_transport(handler)),
    )
    assert result.ok is False
    assert result.reason == "not_loopback"
    assert called is False
