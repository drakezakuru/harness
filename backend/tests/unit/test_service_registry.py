import json

import httpx
import pytest

from swarmdeck.services import service_registry as reg


def entry(name="a", url="http://127.0.0.1:1/health"):
    return {"name": name, "title": "Служба", "health_url": url}


@pytest.mark.parametrize("bad", [
    [entry(url="http://example.com/health")], [entry(url="https://127.0.0.1/health")], [entry(url="http://10.0.0.5/health")],
    [entry(url="http://user:pw@127.0.0.1/health")], [entry(name="Bad Name")], [entry(), entry()], "x", [{"name": "a"}],
    [{**entry(), "extra": 1}], [entry(name=f"n{i}") for i in range(31)],
])
def test_the_registry_accepts_only_loopback_http_with_unique_names(bad):
    with pytest.raises(reg.RegistryError):
        reg.parse_registry(bad)


def test_loopback_forms_are_accepted():
    items = reg.parse_registry([entry("a", "http://127.0.0.1:2/h"), entry("b", "http://localhost:3/h"), entry("c", "http://[::1]:4/h")])
    assert [i.name for i in items] == ["a", "b", "c"]


async def run(handler, name="svc"):
    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        return await reg.probe(client, reg.ServiceEntry(name, "Служба", "http://127.0.0.1:9/health"))


async def test_a_pool_bridge_shows_only_counters_never_key_identifiers():
    body = {"ok": True, "alive": 723, "cooldown": 1, "dead": 0, "parked": 0, "total": 724, "keys": {"sk-secret-1": {"status": "alive"}}, "token": "sk-x"}
    item = await run(lambda request: httpx.Response(200, json=body))
    assert item["state"] == "ok" and item["details"] == {"ok": True, "alive": 723, "cooldown": 1, "dead": 0, "parked": 0, "total": 724}
    assert "sk-" not in json.dumps(item)


async def test_unhealthy_unreachable_and_error_answers_are_told_apart():
    assert (await run(lambda r: httpx.Response(200, json={"status": "ok", "upstream": "Nous Portal", "authenticated": False})))["state"] == "degraded"
    assert (await run(lambda r: httpx.Response(200, json={"ok": False})))["state"] == "degraded"
    assert (await run(lambda r: httpx.Response(200, text="OK")))["state"] == "ok"
    assert (item := await run(lambda r: httpx.Response(503)))["state"] == "down" and item["http_status"] == 503

    def boom(request):
        raise httpx.ConnectError("нет связи")

    assert (await run(boom))["state"] == "down"
    huge = await run(lambda r: httpx.Response(200, content=b"x" * 500_000))
    assert huge["state"] == "ok" and huge["details"] == {}
