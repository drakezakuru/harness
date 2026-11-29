"""Реестр инструментов: схема, CRUD владельца, роли, провайдер поиска и вызов инструмента агентом с допуском по бюджету."""

import json
import uuid

import httpx
import pytest
from sqlalchemy import func, select, text
from test_credentials_lifecycle import _ingest, _material

from swarmdeck.api.app import create_app
from swarmdeck.api.auth import AuthContext
from swarmdeck.api.testing import FixedOwnerAuthenticator
from swarmdeck.core.db import transaction
from swarmdeck.core.models.core import ExternalOperation
from swarmdeck.core.models.usage import UsageEventRow
from swarmdeck.services import budget, tool_registry
from swarmdeck.services.artifacts import ArtifactStorage
from swarmdeck.services.commands import PrincipalKind
from swarmdeck.services.tools import ToolService
from swarmdeck.testing.runs import start_run
from swarmdeck.wire.errors import ErrorCode, SwarmError

pytestmark = pytest.mark.pg
PRODUCER = uuid.UUID(int=74)
OWNER = uuid.uuid4()


@pytest.fixture(autouse=True)
def _recorded(recorded_events):
    return recorded_events


class Resolver:
    async def resolve(self, host):
        return ["93.184.216.34"]


class Provider(httpx.AsyncBaseTransport):
    def __init__(self, status=200, boom=False):
        self.status, self.boom, self.sent = status, boom, 0

    async def handle_async_request(self, request):
        self.sent += 1
        if self.boom:
            raise httpx.ReadTimeout("slow")
        if self.status != 200:
            return httpx.Response(self.status, text="nope")
        return httpx.Response(200, json={"results": [{"url": "https://acme.example/free", "title": "Акция", "excerpts": ["кредиты"]}]})


def body(payload, revision=None):
    return {"schema_version": "0.2", "command_id": str(uuid.uuid4()), "expected_revision": revision, "payload": payload}


@pytest.fixture
def make(sessionmaker, tmp_path):
    keys, hmac_key = _material()

    def build(transport=None):
        storage = ArtifactStorage(tmp_path / "blobs", trusted_model_safe_producers=[PRODUCER])
        tools = ToolService(sessionmaker, storage=storage, producer_id=PRODUCER, resolver=Resolver(), keys=keys, registry_transport=transport)
        app = create_app(sessionmaker, FixedOwnerAuthenticator(OWNER), tools=tools)
        app.state.tool_check_resolver = Resolver()
        app.state.tool_check_transport = httpx.MockTransport(lambda r: httpx.Response(401))
        return tools, httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")

    build.keys, build.hmac = keys, hmac_key
    return build


async def credential(sessionmaker, make):
    async with transaction(sessionmaker) as session:
        return (await _ingest(session, make.keys, make.hmac, label=f"k-{uuid.uuid4().hex[:6]}")).credential_id


async def create(client, **kw):
    payload = {"name": "parallel-search", "adapter": "parallel_search", "base_url": "https://api.parallel.ai", **kw}
    response = await client.post("/api/tools", json=body(payload))
    assert response.status_code == 201, response.text
    return response.json()["result"]


async def test_migration_creates_defaults_and_runtime_privileges(sessionmaker):
    async with transaction(sessionmaker) as session:
        row = (await session.execute(text("SELECT search_provider, revision FROM tool_settings"))).one()
        kinds = await session.scalar(text("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'ck_external_operations_kind'"))
    assert tuple(row) == ("searxng", 1) and "tool_call" in kinds


async def test_owner_creates_edits_and_enables_a_tool_with_cas_roles_and_key(sessionmaker, make):
    _, client = make()
    cid = await credential(sessionmaker, make)
    async with client:
        tool = await create(client)
        assert tool["enabled"] is False and tool["price_per_call_usd"] is None and tool["roles"] == ["finder", "researcher"]
        assert tool["host"] == "api.parallel.ai" and tool["kind"] == "search" and tool["auth_scheme"] == "x_api_key"
        url = f"/api/tools/{tool['tool_id']}"
        no_key = await client.patch(url, json=body({"enabled": True}, tool["revision"]))
        assert no_key.status_code == 409
        done = await client.patch(url, json=body({"enabled": True, "credential_id": str(cid), "price_per_call_usd": "0.01", "roles": ["researcher"]}, tool["revision"]))
        assert done.status_code == 200, done.text
        result = done.json()["result"]
        assert result["enabled"] and result["price_per_call_usd"] == "0.01" and result["roles"] == ["researcher"]
        assert result["credential"]["manual_enabled"] is True
        stale = await client.patch(url, json=body({"price_per_call_usd": "0.02"}, tool["revision"]))
        assert stale.status_code == 409
        for bad in ({"price_per_call_usd": "-1"}, {"roles": ["nobody"]}, {"surprise": 1}, {"base_url": "http://api.parallel.ai"}):
            r = await client.patch(url, json=body(bad, result["revision"]))
            assert r.status_code in (400, 403, 422), (bad, r.text)
        dup = await client.post("/api/tools", json=body({"name": "parallel-search", "adapter": "parallel_search", "base_url": "https://api.parallel.ai"}))
        assert dup.status_code == 409
        listing = (await client.get("/api/tools")).json()
        assert [t["name"] for t in listing["items"]] == ["parallel-search"] and listing["search"]["search_provider"] == "searxng"
        checked = await client.post(f"{url}/check", json=body({}))
        assert checked.json()["result"]["check"] == {"reachable": True, "http_status": 401, "paid_call": False}


async def test_search_provider_needs_an_enabled_parallel_tool(sessionmaker, make):
    _, client = make()
    cid = await credential(sessionmaker, make)
    async with client:
        before = (await client.get("/api/settings/search-provider")).json()
        refused = await client.patch("/api/settings/search-provider", json=body({"search_provider": "parallel"}, before["revision"]))
        assert refused.status_code == 409
        tool = await create(client)
        await client.patch(f"/api/tools/{tool['tool_id']}", json=body({"enabled": True, "credential_id": str(cid)}, tool["revision"]))
        ok = await client.patch("/api/settings/search-provider", json=body({"search_provider": "parallel"}, before["revision"]))
        assert ok.status_code == 200 and ok.json()["result"]["search_provider"] == "parallel"
        wrong = await client.patch("/api/settings/search-provider", json=body({"search_provider": "bing"}, ok.json()["result"]["revision"]))
        assert wrong.status_code == 422 or wrong.status_code == 400


async def _enabled_tool(client, sessionmaker, make, *, price="0.01", roles=("researcher",)):
    cid = await credential(sessionmaker, make)
    tool = await create(client)
    patch = {"enabled": True, "credential_id": str(cid), "roles": list(roles), "price_per_call_usd": price}
    done = await client.patch(f"/api/tools/{tool['tool_id']}", json=body(patch, tool["revision"]))
    assert done.status_code == 200, done.text
    return tool["tool_id"]


async def _budget(sessionmaker, limit="1"):
    async with transaction(sessionmaker) as session:
        await budget.edit_budget_policy(session, "paid_global", limit_usd=limit, window_seconds=86400, enabled=True, configured=True)


async def _call(tools, run, auth, **kw):
    args = dict(auth=auth, run_token=run.run_token, command_id=uuid.uuid4(), tool="parallel-search", query="free credits", limit=5, url=None)
    args.update(kw)
    return await tools.call_tool(**args)


def _auth(run):
    return AuthContext(principal_id=uuid.UUID(run.run_id), principal_kind=PrincipalKind.run, task_id=uuid.UUID(run.task_id), run_id=uuid.UUID(run.run_id), capability_refs=("tools.call",))


async def _count(sessionmaker, model):
    async with transaction(sessionmaker) as session:
        return await session.scalar(select(func.count()).select_from(model))


async def test_a_paid_call_is_admitted_sent_once_settled_and_replayed_without_a_second_send(sessionmaker, make):
    provider = Provider()
    tools, client = make(provider)
    async with client:
        await _enabled_tool(client, sessionmaker, make)
    await _budget(sessionmaker)
    run = await start_run(sessionmaker, capabilities=("tools.call",))
    auth, command = _auth(run), uuid.uuid4()
    first = await _call(tools, run, auth, command_id=command)
    assert first.items == [{"title": "Акция", "url": "https://acme.example/free", "snippet": "кредиты"}] and provider.sent == 1
    again = await _call(tools, run, auth, command_id=command)
    assert provider.sent == 1 and again.operation_id == first.operation_id and again.replayed
    async with transaction(sessionmaker) as session:
        op = await session.scalar(select(ExternalOperation))
        usage = (await session.scalars(select(UsageEventRow))).all()
    assert op.kind == "tool_call" and op.state == "succeeded"
    assert any(str(u.cost_usd) == "0.010000000000" or float(u.cost_usd or 0) == 0.01 for u in usage)


async def test_unknown_price_is_refused_before_any_operation_exists(sessionmaker, make):
    provider = Provider()
    tools, client = make(provider)
    async with client:
        await _enabled_tool(client, sessionmaker, make, price=None)
    await _budget(sessionmaker)
    run = await start_run(sessionmaker, capabilities=("tools.call",))
    with pytest.raises(SwarmError) as info:
        await _call(tools, run, _auth(run))
    assert info.value.code is ErrorCode.budget_unknown and "цена неизвестна" in info.value.message
    assert provider.sent == 0 and await _count(sessionmaker, ExternalOperation) == 0


async def test_budget_limit_role_and_capability_gates_refuse_without_sending(sessionmaker, make):
    provider = Provider()
    tools, client = make(provider)
    async with client:
        await _enabled_tool(client, sessionmaker, make, price="0.5", roles=("finder",))
    await _budget(sessionmaker, limit="1")
    run = await start_run(sessionmaker, capabilities=("tools.call",))  # роль задачи — researcher, а инструмент разрешён finder
    with pytest.raises(SwarmError) as info:
        await _call(tools, run, _auth(run))
    assert info.value.code is ErrorCode.forbidden
    no_cap = await start_run(sessionmaker, capabilities=("task.control",), prepare_dispatch=False, holder_id=run.holder_id)
    with pytest.raises(SwarmError) as info:
        await _call(tools, no_cap, _auth(no_cap))
    assert info.value.code is ErrorCode.forbidden
    async with transaction(sessionmaker) as session:
        await session.execute(text("INSERT INTO tool_role_allow (tool_id, role) SELECT tool_id, 'researcher' FROM tool_defs"))
    await _call(tools, run, _auth(run))
    await _call(tools, run, _auth(run))
    with pytest.raises(SwarmError) as info:
        await _call(tools, run, _auth(run))
    assert info.value.code is ErrorCode.budget_exceeded and provider.sent == 2


@pytest.mark.parametrize(("provider", "code", "state"), [
    (Provider(status=500), ErrorCode.dependency_unavailable, "failed"),
    (Provider(boom=True), ErrorCode.operation_unknown, "unknown"),
])
async def test_provider_errors_and_timeouts_settle_with_unknown_cost(sessionmaker, make, provider, code, state):
    tools, client = make(provider)
    async with client:
        await _enabled_tool(client, sessionmaker, make)
    await _budget(sessionmaker)
    run = await start_run(sessionmaker, capabilities=("tools.call",))
    with pytest.raises(SwarmError) as info:
        await _call(tools, run, _auth(run))
    assert info.value.code is code
    async with transaction(sessionmaker) as session:
        op = await session.scalar(select(ExternalOperation))
        usage = (await session.scalars(select(UsageEventRow))).all()
    assert op.state == state and usage and all(u.cost_usd is None for u in usage)


async def test_search_goes_through_parallel_only_when_selected_and_falls_back_otherwise(sessionmaker, make):
    class Searx:
        async def search(self, query, *, language, limit):
            from swarmdeck.services.tools import SearchItem

            return [SearchItem("S", "https://searx.example/a", "s")]

    provider = Provider()
    tools, client = make(provider)
    tools._search = Searx()
    async with client:
        tool_id = await _enabled_tool(client, sessionmaker, make)
        await _budget(sessionmaker)
        run = await start_run(sessionmaker, capabilities=("tools.search",))
        auth = _auth(run)
        first = await tools.search(auth=auth, run_token=run.run_token, command_id=uuid.uuid4(), query="q", language=None, limit=3)
        assert first.items[0]["url"] == "https://searx.example/a" and provider.sent == 0
        settings = (await client.get("/api/settings/search-provider")).json()
        await client.patch("/api/settings/search-provider", json=body({"search_provider": "parallel"}, settings["revision"]))
        second = await tools.search(auth=auth, run_token=run.run_token, command_id=uuid.uuid4(), query="q", language=None, limit=3)
        assert second.items[0]["url"] == "https://acme.example/free" and provider.sent == 1
        async with transaction(sessionmaker) as session:
            await tool_registry.update_tool(session, uuid.UUID(tool_id), expected_revision=(await tool_registry.get_tool(session, uuid.UUID(tool_id))).revision, actor_id=OWNER, enabled=False)
        third = await tools.search(auth=auth, run_token=run.run_token, command_id=uuid.uuid4(), query="q", language=None, limit=3)
        assert third.items[0]["url"] == "https://searx.example/a"


class FastEmptyProvider(httpx.AsyncBaseTransport):
    def __init__(self):
        self.modes = []

    async def handle_async_request(self, request):
        mode = json.loads(request.content)["mode"]
        self.modes.append(mode)
        results = [{"url": "https://acme.example/free", "title": "Акция", "excerpts": ["кредиты"]}] if mode == "advanced" else []
        return httpx.Response(200, json={"results": results})


async def test_empty_fast_search_is_rechecked_once_in_precise_mode_and_both_calls_are_priced(sessionmaker, make):
    provider = FastEmptyProvider()
    tools, client = make(provider)
    async with client:
        await _enabled_tool(client, sessionmaker, make, price="0.001")
    await _budget(sessionmaker)
    run = await start_run(sessionmaker, capabilities=("tools.call",))
    result = await _call(tools, run, _auth(run))
    assert provider.modes == ["fast", "advanced"] and [i["url"] for i in result.items] == ["https://acme.example/free"]
    async with transaction(sessionmaker) as session:
        costs = sorted(float(u.cost_usd) for u in (await session.scalars(select(UsageEventRow))).all() if u.cost_usd is not None)
    assert costs == [0.001, 0.005]
