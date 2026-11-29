"""Адаптеры инструментов реестра: запросы, разбор ответов, ошибки без утечки ключа, граница хоста и импорт ключей."""

import asyncio
import json

import httpx
import pytest

from dontdo.guards import network as net
from dontdo.guards.base import GuardViolation
from swarmdeck.gateway import tool_adapters as ta
from swarmdeck.ops.tools_import import MAPPING, parse_env
from swarmdeck.services import tool_calls, tool_registry
from swarmdeck.wire.errors import ErrorCode, SwarmError

KEY = "test-key-" + "value-123"


class Resolver:
    async def resolve(self, host):
        return ["93.184.216.34"]


class PrivateResolver:
    async def resolve(self, host):
        return ["10.0.0.5"]


def run(adapter_name, base, handler, *, data=None, scheme=None):
    adapter = ta.ADAPTERS[adapter_name]
    data = data or ta.ToolInput("free credits", 5, url="https://acme.example/pricing")

    async def go():
        pinned = await ta.pin_tool(base, adapter, Resolver())
        return await ta.execute(
            adapter, base_url=base, auth_scheme=scheme or adapter.default_auth, secret=KEY, data=data, pinned=pinned,
            transport=httpx.MockTransport(handler),
        )

    return asyncio.run(go())


def test_parallel_builds_the_documented_request_and_parses_results():
    seen = {}

    def handler(request):
        seen.update(url=str(request.url), key=request.headers.get("x-api-key"), body=json.loads(request.content), host=request.headers["host"])
        return httpx.Response(200, json={"results": [
            {"url": "https://a.example/x", "title": "A", "excerpts": ["one", "two"]}, {"title": "no url"}, "junk",
        ]})

    items = run("parallel_search", "https://api.parallel.ai", handler)
    assert seen["key"] == KEY and seen["host"] == "api.parallel.ai"
    assert seen["body"]["search_queries"] == ["free credits"] and seen["body"]["advanced_settings"]["max_results"] == 5
    assert seen["url"].startswith("https://93.184.216.34") and seen["url"].endswith("/v1/search")
    assert items == [ta.ToolItem("A", "https://a.example/x", "one two")]


def test_tinyfish_needs_a_url_and_requires_a_completed_run():
    adapter = ta.ADAPTERS["tinyfish"]
    with pytest.raises(ValueError):
        adapter.validate(ta.ToolInput("goal"))
    with pytest.raises(ValueError):
        adapter.validate(ta.ToolInput("goal", url="http://127.0.0.1/x"))
    ok = run("tinyfish", "https://agent.tinyfish.ai", lambda r: httpx.Response(200, json={"status": "COMPLETED", "result": {"a": 1}}))
    assert ok[0].snippet == '{"a": 1}'
    with pytest.raises(ta.ProviderRejected):
        run("tinyfish", "https://agent.tinyfish.ai", lambda r: httpx.Response(200, json={"status": "FAILED", "error": "boom"}))


def test_x_search_uses_bearer_and_keeps_only_numeric_ids():
    seen = {}

    def handler(request):
        seen.update(auth=request.headers.get("authorization"), params=dict(request.url.params))
        return httpx.Response(200, json={"data": [{"id": "123", "text": "hello"}, {"id": "x1", "text": "bad"}, {"id": "5"}]})

    items = run("x_recent_search", "https://api.x.com", handler)
    assert seen["auth"] == "Bearer " + KEY and seen["params"]["max_results"] == "10"
    assert [i.url for i in items] == ["https://x.com/i/web/status/123"]
    with pytest.raises(ValueError):
        ta.ADAPTERS["x_recent_search"].validate(ta.ToolInput("q" * 513))


@pytest.mark.parametrize(("status", "reason"), [(401, "auth_rejected"), (429, "rate_limited"), (500, "status_500")])
def test_provider_errors_are_definite_and_do_not_echo_the_body_or_the_key(status, reason):
    with pytest.raises(ta.ProviderRejected) as info:
        run("parallel_search", "https://api.parallel.ai", lambda r: httpx.Response(status, text="secret " + KEY))
    assert info.value.reason == reason and KEY not in repr(info.value)


def test_timeouts_transport_errors_oversize_and_bad_json_are_unknown_outcomes():
    def boom(request):
        raise httpx.ConnectError("down " + KEY)

    for handler, reason in (
        (boom, "transport_error"),
        (lambda r: httpx.Response(200, content=b"x" * (ta.MAX_RESPONSE_BYTES + 1)), "response_too_large"),
        (lambda r: httpx.Response(200, content=b"not json"), "bad_json"),
    ):
        with pytest.raises(ta.OutcomeUnknown) as info:
            run("parallel_search", "https://api.parallel.ai", handler)
        assert info.value.reason == reason and KEY not in repr(info.value)


def test_timeout_is_an_unknown_outcome(monkeypatch):
    monkeypatch.setattr(ta.ParallelSearch, "deadline_seconds", 0.05)

    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json={})

    with pytest.raises(ta.OutcomeUnknown) as info:
        run("parallel_search", "https://api.parallel.ai", slow)
    assert info.value.reason in {"timeout", "transport_error"}


def test_registry_host_guard_accepts_public_https_names_only():
    assert net.registry_host("https://API.parallel.ai:443/") == "api.parallel.ai"
    for bad in (
        "http://api.parallel.ai", "https://api.parallel.ai:8443", "https://user:pw@api.parallel.ai", "https://api.parallel.ai?x=1",
        "https://api.parallel.ai#f", "https://127.0.0.1", "https://localhost", "https://intranet", "https://db.internal", "https://[::1]",
        "https://0x7f.1", "", "https://a b.example",
    ):
        with pytest.raises(GuardViolation):
            net.registry_host(bad)
    assert net.allowed_registry_url("https://api.x.com/2/tweets", ["API.X.COM"])
    assert not net.allowed_registry_url("https://evil.example/2/tweets", ["api.x.com"])
    assert not net.allowed_registry_url("http://api.x.com/", ["api.x.com"])


def test_private_dns_answers_are_refused_before_sending():
    adapter = ta.ADAPTERS["parallel_search"]
    with pytest.raises(GuardViolation):
        asyncio.run(ta.pin_tool("https://api.parallel.ai", adapter, PrivateResolver()))


def _tool(**kw):
    import uuid
    from decimal import Decimal

    values = dict(
        tool_id=uuid.uuid4(), name="p", kind="search", adapter="parallel_search", base_url="https://api.parallel.ai", host="api.parallel.ai",
        auth_scheme="x_api_key", credential_id=uuid.uuid4(), price_per_call_usd=Decimal("0.01"), enabled=True, revision=1,
        roles=("researcher",), created_at="", updated_at="", credential=None,
    )
    values.update(kw)
    return tool_registry.ToolDef(**values)


def test_unknown_price_disabled_wrong_role_and_missing_key_are_refused_before_any_operation():
    tool_calls.check_callable(_tool(), "researcher")
    with pytest.raises(SwarmError) as info:
        tool_calls.check_callable(_tool(price_per_call_usd=None), "researcher")
    assert info.value.code is ErrorCode.budget_unknown and "цена неизвестна" in info.value.message
    for kw, role, code in (
        ({"enabled": False}, "researcher", ErrorCode.forbidden), ({}, "finder", ErrorCode.forbidden),
        ({"credential_id": None}, "researcher", ErrorCode.dependency_unavailable),
    ):
        with pytest.raises(SwarmError) as info:
            tool_calls.check_callable(_tool(**kw), role)
        assert info.value.code is code


def test_price_parsing_accepts_money_strings_or_null_only():
    assert tool_registry.parse_price(None) is None
    assert str(tool_registry.parse_price("0.005")) == "0.005"
    for bad in (1, 0.5, "-1", "abc", ""):
        with pytest.raises(SwarmError):
            tool_registry.parse_price(bad)


def test_env_parsing_takes_known_variables_and_never_returns_unknown_ones():
    text = "\n".join([
        "# comment", "PARALLEL_API_KEY=" + KEY, "export TINYFISH_API_KEY='quoted-value'", 'X_API_BEARER_TOKEN="b-token"',
        "X_API_CONSUMER_KEY=", "OTHER_SECRET=nope", "garbage line",
    ])
    found = parse_env(text)
    assert found == {"PARALLEL_API_KEY": KEY, "TINYFISH_API_KEY": "quoted-value", "X_API_BEARER_TOKEN": "b-token"}
    assert set(MAPPING) >= set(found)


def test_parallel_uses_fast_mode_and_advanced_when_precise():
    parallel = ta.ADAPTERS["parallel_search"]
    fast, precise = ta.ToolInput("q", 5), ta.ToolInput("q", 5, precise=True)
    assert parallel.build(fast).json_body["mode"] == "fast" and parallel.reserve_units(fast) == 1
    assert parallel.build(precise).json_body["mode"] == "advanced" and parallel.reserve_units(precise) == 5


def test_tinyfish_caps_steps_and_settles_by_steps_taken():
    adapter, data = ta.ADAPTERS["tinyfish"], ta.ToolInput("goal", 5, url="https://acme.example/")
    assert adapter.build(data).json_body["agent_config"]["max_steps"] == 30 and adapter.reserve_units(data) == 30
    assert adapter.settled_units({"num_of_steps": 7}, data) == 7
    assert adapter.settled_units({"num_of_steps": 900}, data) == 30 and adapter.settled_units({}, data) == 30


def test_x_reserves_requested_posts_up_to_fifty_and_settles_by_returned_posts():
    adapter = ta.ADAPTERS["x_recent_search"]
    assert adapter.reserve_units(ta.ToolInput("q", 3)) == 10 and adapter.reserve_units(ta.ToolInput("q", 80)) == 50
    assert adapter.build(ta.ToolInput("q", 80)).params["max_results"] == 50
    assert adapter.settled_units({"data": [{}] * 4}, ta.ToolInput("q", 30)) == 4
    assert adapter.settled_units({}, ta.ToolInput("q", 30)) == 30
